"""Optional second-stage wake check.

Disabled unless ``WAKE_VERIFY_URL`` is set. A streaming wake (controller
scoring, or shadow) POSTs the pre-roll held by ``em_wake_samples`` — about
1.5s ending at the crossing — with the score, the device id and the frame
RMS. The checker answers ``{"accept": true}`` or ``{"accept": false}``
within ``WAKE_VERIFY_TIMEOUT_MS`` (default 300). A timeout, a transport
error, or a body that is not that object follows ``WAKE_VERIFY_ON_ERROR``,
which defaults to accept, so a checker that is down does not silence the
house.

Private listening used to have no pre-roll on this side: the Echo opens the
session after its own wake word, and that audio is not fed into the capture
ring. Firmware that announces a clip sends it on the wake itself
(``oww_wake`` ``preRoll``, about 1.5s ending at the crossing). Those wakes
are checked. A private wake with no clip is still not sent — older firmware
has nothing to check, and an empty POST is not a second opinion.

Nothing here is a default host: the URL is the operator's. The hook stays
off when the URL is empty, and a timeout or a transport error follows
``WAKE_VERIFY_ON_ERROR``, which defaults to accept.

Personal wake phrases (HV-63, em_multiwake) are checked here too, and the
rules for them are the opposite of the house word's. The POST says which
classifier fired (``model``), its phrase and ``personal: "1"``; the checker
identifies the speaker on the pre-roll, which takes 400-600ms, so the wait is
``WAKE_VERIFY_PERSONAL_TIMEOUT_MS`` (default 1500, 300-2500). A personal wake
is accepted only on ``{"accept": true, "person_ok": true}``. Everything else
rejects it — a timeout, a transport error, a bad body, no clip, and no
checker configured at all — whatever ``WAKE_VERIFY_ON_ERROR`` says: a
personal phrase that cannot be proved to be its person is ignored, silently.
The house word keeps ``WAKE_VERIFY_TIMEOUT_MS`` and ``WAKE_VERIFY_ON_ERROR``
exactly as they were.
"""

from __future__ import annotations

import array
import asyncio
import base64
import logging
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass

import aiohttp

import em_oww_models
import em_state
import em_wake_samples

log = logging.getLogger("echomuse.wakeverify")

DEFAULT_TIMEOUT_MS = 300
DEFAULT_ON_ERROR = "accept"
TIMEOUT_MIN_MS = 50
TIMEOUT_MAX_MS = 2000
# A personal phrase waits for voice identification on the pre-roll. Bounded
# well inside the Echo's 3s ack clock, which also has to hold arbitration.
DEFAULT_PERSONAL_TIMEOUT_MS = 1500
PERSONAL_TIMEOUT_MIN_MS = 300
PERSONAL_TIMEOUT_MAX_MS = 2500


@dataclass(frozen=True)
class Settings:
    url: str = ""
    timeout_s: float = DEFAULT_TIMEOUT_MS / 1000.0
    on_error: str = DEFAULT_ON_ERROR
    personal_timeout_s: float = DEFAULT_PERSONAL_TIMEOUT_MS / 1000.0

    @property
    def enabled(self) -> bool:
        return bool(self.url)


_cached: Settings | None = None

# Explicit {"accept": true} only. A disabled checker, a timeout, and the
# on-error accept all return True from finish() and must not unlock the
# speech-gate near-miss — that would send sub-threshold audio on every
# install that has no checker. The generation is bumped when a wake is
# abandoned or a non-wake turn starts, so a stale accept cannot leak.
_gen: dict[str, int] = {}
_accept_gen: dict[str, int] = {}


def _bump(device_id: str) -> int:
    n = _gen.get(device_id, 0) + 1
    _gen[device_id] = n
    _accept_gen.pop(device_id, None)
    return n


def consume_accept(device_id: str) -> bool:
    """True once, when this device's current wake was an explicit accept."""
    gen = _accept_gen.pop(device_id, None)
    return gen is not None and _gen.get(device_id) == gen


def accepted(device_id: str) -> bool:
    """True when this wake's checker returned an explicit accept.

    Does not consume the mark. The speech gate still takes it once, later.
    """
    gen = _accept_gen.get(device_id)
    return gen is not None and _gen.get(device_id) == gen


# The check `begin` started for a device, so a later decision can wait for
# the explicit accept without starting a second POST.
_inflight: dict[str, asyncio.Task] = {}


def inflight(device_id: str) -> asyncio.Task | None:
    """The check still running for this device, or None."""
    task = _inflight.get(device_id)
    if task is None or task.done():
        return None
    return task


def bind_turn(device, is_wakeword: bool) -> str:
    """Clear a stale near-miss mark. A non-wake turn also drops the accept.

    Returns "" so a log line can call it without changing the text.
    """
    device.gate_near_miss = False
    if not is_wakeword:
        _bump(getattr(device, "device_id", "") or "")
    return ""


def _ms(env: Mapping[str, str], key: str, default: int, lo: int, hi: int) -> int:
    raw = str(env.get(key, "") or "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        value = default
    return min(hi, max(lo, value))


def parse_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = {} if env is None else env
    url = str(env.get("WAKE_VERIFY_URL", "") or "").strip()
    timeout_ms = _ms(env, "WAKE_VERIFY_TIMEOUT_MS", DEFAULT_TIMEOUT_MS,
                     TIMEOUT_MIN_MS, TIMEOUT_MAX_MS)
    personal_ms = _ms(env, "WAKE_VERIFY_PERSONAL_TIMEOUT_MS", DEFAULT_PERSONAL_TIMEOUT_MS,
                      PERSONAL_TIMEOUT_MIN_MS, PERSONAL_TIMEOUT_MAX_MS)
    on_error = str(env.get("WAKE_VERIFY_ON_ERROR", DEFAULT_ON_ERROR) or "").strip().lower()
    if on_error not in ("accept", "reject"):
        on_error = DEFAULT_ON_ERROR
    return Settings(url=url, timeout_s=timeout_ms / 1000.0, on_error=on_error,
                    personal_timeout_s=personal_ms / 1000.0)


def settings() -> Settings:
    """Process settings, read once. Tests pass ``parse_settings`` around this."""
    global _cached
    if _cached is None:
        _cached = parse_settings(os.environ)
    return _cached


def classify(has_session: bool, streaming: bool | None) -> str:
    """``private`` has no pre-roll. ``stream`` is controller scoring or shadow."""
    if has_session or streaming is False:
        return "private"
    if streaming is True:
        return "stream"
    return "unknown"


def verdict(body, *, on_error: str) -> bool:
    """True accepts the wake. A missing or non-bool ``accept`` is an error."""
    accept = body.get("accept") if isinstance(body, dict) else None
    if isinstance(accept, bool):
        return accept
    return on_error != "reject"


def personal_verdict(body) -> bool:
    """A personal phrase: True only for ``accept`` AND ``person_ok``, both
    the JSON ``true``. A missing, null or non-bool field is a reject."""
    return (isinstance(body, dict) and body.get("accept") is True
            and body.get("person_ok") is True)


# The fields of the checker's answer a log line may carry. No audio, no
# tokens, no addresses: the person is a voice-ID key, the rest numbers.
DECISION_FIELDS = ("phrase", "personal", "person", "person_score",
                   "person_margin", "person_ok", "why", "lock_rule")

# device_id -> the last answer's DECISION_FIELDS, for the log and the tests.
last_decision: dict[str, dict] = {}


def decision(body) -> dict:
    """The contract's response fields from a body, typed; absent as None."""
    if not isinstance(body, dict):
        return {}
    out = {}
    for key in DECISION_FIELDS:
        v = body.get(key)
        if key in ("personal", "person_ok"):
            v = v if isinstance(v, bool) else None
        elif key in ("person_score", "person_margin"):
            v = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
        else:
            v = v if isinstance(v, str) else None
        out[key] = v
    return out


def _decision_text(d: dict) -> str:
    if not d:
        return ""
    bits = []
    for key in ("phrase", "person", "person_score", "person_margin", "person_ok", "why"):
        v = d.get(key)
        if v is None or v == "":
            continue
        bits.append(f"{key}={v:.3f}" if isinstance(v, float) else f"{key}={v}")
    return f" ({' '.join(bits)})" if bits else ""


def _fallback(cfg: Settings, device_id: str, reason: str,
              personal: bool = False) -> bool:
    accept = cfg.on_error != "reject" and not personal
    log.info("wake verify %s %s%s — %s", device_id, reason,
             " (personal phrase, fails closed)" if personal else "",
             "accept" if accept else "reject")
    return accept


def primary_model(device_id: str) -> str:
    """The stem of the device's configured wake word, "" when unknown."""
    live = em_state.devices.get(device_id)
    return em_oww_models.prediction_key(getattr(live, "oww_model", "") or "")


async def post_json(url: str, payload: dict, timeout_s: float) -> tuple[int, dict | None]:
    timeout = aiohttp.ClientTimeout(total=timeout_s)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=payload) as resp:
            try:
                body = await resp.json(content_type=None)
            except Exception:
                body = None
            return resp.status, body if isinstance(body, dict) else None


def _note_explicit(device_id: str, gen: int | None) -> None:
    if gen is None or _gen.get(device_id) == gen:
        _accept_gen[device_id] = _gen.get(device_id, 0) if gen is None else gen


def budget_left_s(cfg: Settings, t0: float | None) -> float:
    """What is left of the personal check's budget, whose clock starts at
    the wake event (HV-80 A3), not at the POST."""
    if t0 is None:
        return cfg.personal_timeout_s
    return cfg.personal_timeout_s - (asyncio.get_event_loop().time() - t0)


async def check(cfg: Settings, *, device_id: str, score, rms, pcm: bytes,
                post=None, gen: int | None = None, model: str | None = None,
                phrase: str = "", personal: bool = False,
                post_audio=None, t0: float | None = None) -> bool:
    """POST one clip. Empty URL accepts without a request — except for a
    personal phrase, which no checker can vouch for and is rejected.

    HV-80 A3, personal only: `post_audio` (a coroutine function) collects up
    to 500 ms of session audio after the crossing, appended to the pre-roll
    so the checker hears the whole phrase; the POST says how much
    (`post_ms`) and how long it has left (`budget_ms`), and the request's
    own timeout is what remains of the budget since the wake (`t0`)."""
    if not cfg.enabled:
        if personal:
            return _fallback(cfg, device_id, "no checker configured", personal)
        return True
    if personal and not pcm:
        return _fallback(cfg, device_id, "no clip", personal)
    extra = {}
    if personal and (post_audio is not None or t0 is not None):
        tail = b""
        if post_audio is not None:
            try:
                tail = await post_audio() or b""
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("wake verify: post-crossing audio")
                tail = b""
        pcm = pcm + tail
        post_ms = (len(tail) // 2) * 1000 // em_wake_samples.SAMPLE_RATE
        left = budget_left_s(cfg, t0)
        extra = {"post_ms": post_ms, "budget_ms": max(0, int(left * 1000))}
        task = asyncio.current_task()
        if task is not None:
            task.em_post_ms = post_ms  # type: ignore[attr-defined]
        if left <= 0:
            return _fallback(cfg, device_id, "timeout", personal)
    post = post_json if post is None else post
    wav = em_wake_samples.encode_wav(pcm) if pcm else b""
    payload = {
        "device_id": device_id,
        "score": None if score is None else round(float(score), 4),
        "rms": None if rms is None else round(float(rms), 6),
        "sample_rate": em_wake_samples.SAMPLE_RATE,
        "audio_wav_b64": base64.b64encode(wav).decode("ascii") if wav else "",
        # HV-63: which classifier fired. The phrase is lowercase, "" for
        # the house word; "personal" is a string on this wire, "1" or "0".
        "model": primary_model(device_id) if model is None else model,
        "phrase": phrase or "",
        "personal": "1" if personal else "0",
        **extra,
    }
    timeout_s = cfg.personal_timeout_s if personal else cfg.timeout_s
    if extra:
        timeout_s = extra["budget_ms"] / 1000.0
    try:
        status, body = await post(cfg.url, payload, timeout_s)
    except asyncio.TimeoutError:
        return _fallback(cfg, device_id, "timeout", personal)
    except aiohttp.ClientError:
        return _fallback(cfg, device_id, "error", personal)
    except Exception:
        log.exception("wake verify error")
        return _fallback(cfg, device_id, "error", personal)
    if status >= 400:
        return _fallback(cfg, device_id, f"http {status}", personal)
    if not isinstance(body, dict) or not isinstance(body.get("accept"), bool):
        return _fallback(cfg, device_id, "bad response", personal)
    found = decision(body)
    last_decision[device_id] = found
    if personal:
        accepted = personal_verdict(body)
    else:
        accepted = verdict(body, on_error=cfg.on_error)
    if accepted:
        _note_explicit(device_id, gen)
    log.info("wake verify %s — %s%s", device_id, "accept" if accepted else "reject",
             _decision_text(found) if personal or found.get("why") else "")
    return accepted


def pcm_rms(pcm: bytes) -> float:
    """RMS of 16-bit little-endian PCM, on the same 0..1 scale as a mic frame."""
    n = len(pcm) // 2
    if n == 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm[: n * 2])
    if sys.byteorder != "little":
        samples.byteswap()
    acc = 0.0
    for s in samples:
        x = s / 32768.0
        acc += x * x
    return (acc / n) ** 0.5


def pcm_for_check(controller_pcm: bytes, dev_wake, source: str) -> bytes:
    """Which clip a streaming wake hands the checker.

    A device wake uses the Echo's own pre-roll when the wake carried one —
    that is the audio the on-device model scored. Anything else uses the
    ring this process already holds.
    """
    if source == "device" and isinstance(dev_wake, dict):
        clip = dev_wake.get("preroll")
        if clip:
            return clip
    return controller_pcm or b""


def begin(*, device_id: str, score, rms, pcm: bytes, streaming: bool | None,
          has_session: bool = False, device_clip: bool = False,
          cfg: Settings | None = None, post=None, model: str | None = None,
          phrase: str = "", personal: bool = False, post_audio=None,
          t0: float | None = None) -> asyncio.Task | None:
    """Start the check, or return None when this wake must not be sent.

    ``device_clip`` is a private (or otherwise non-streaming) wake that
    brought its own pre-roll. Without that clip the wake is not sent.

    A personal phrase is never None: with no checker, or no clip, its task
    resolves to a reject, so ``finish`` cannot read "not checked" as accept.
    """
    cfg = settings() if cfg is None else cfg
    gen = _bump(device_id)
    if not personal:
        if not cfg.enabled:
            return None
        if classify(has_session, streaming) != "stream" and not (device_clip and pcm):
            return None
    task = asyncio.create_task(check(
        cfg, device_id=device_id, score=score, rms=rms, pcm=pcm, post=post,
        gen=gen, model=model, phrase=phrase, personal=personal,
        post_audio=post_audio if personal else None, t0=t0 if personal else None))
    task.em_device_id = device_id  # type: ignore[attr-defined]
    task.em_personal = personal  # type: ignore[attr-defined]
    _inflight[device_id] = task
    return task


def cancel(task: asyncio.Task | None) -> None:
    """Abandon a check. An accept it already recorded cannot outlive this."""
    if task is None:
        return
    device_id = getattr(task, "em_device_id", None)
    if device_id:
        _bump(device_id)
    if not task.done():
        task.cancel()


async def finish(task: asyncio.Task | None) -> bool:
    """Wait for ``begin``. No task means the check is off or does not apply."""
    if task is None:
        return True
    try:
        return bool(await task)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("wake verify failed")
        if getattr(task, "em_personal", False):
            return False
        return settings().on_error != "reject"
