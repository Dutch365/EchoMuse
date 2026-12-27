"""
More than one wake phrase per Echo: personal wake words (HV-63).

An Echo scores its primary wake word (`owwModel`, the house's "Hey Leo") and,
on the same embedding stream, the classifiers in `owwExtraModels`:
``[{"model": "hey_princess_mermaid", "threshold": 0.65, "personal": true}]``.
A crossing names the classifier that won (`oww_wake` `model`); absent, it was
the primary, which is all older firmware can send. With the list empty (the
default) nothing here changes what the controller does.

A PERSONAL phrase belongs to one person. Its wake is accepted only when the
wake check (`em_wakeverify`) says that person said it, and every failure of
that check rejects, silently: no listen_ack, no wake sound, no turn. The Echo
draws no ring for it at the crossing; since HV-80 the controller lights one
as soon as the wake arrives, as the Echo does for Hey Leo, and a reject clears
it (`personal_ring_early` false: the ring comes after the check, as in HV-63).
It barges in as Hey Leo does (HV-389): the reply is cut at the crossing, and
the check decides whether a turn follows.

This module holds what the rest of the controller asks about a wake:

- the phrase catalogue (add-on option ``personal_wake_words``, env
  ``PERSONAL_WAKE_WORDS``): JSON, the shape home-voice-hub owns in
  ``config/personal-wake.json``. Read for the phrase a model stands for (sent
  to the checker and to Home Assistant as ``wake_word_phrase``) and whether it
  is enabled. Empty by default.
- `classify`: what one wake was (primary, personal, which phrase), from what
  this controller last pushed to that Echo.
- one arbiter per phrase. A contest is only ever among wakes of the same
  phrase, compared by score relative to each Echo's threshold, so a Hey Leo in
  one room never cancels a personal phrase in another.
- install-before-switch for the extras: a config lists an extra only once the
  Echo is known to hold its classifier at the controller's md5 (`hold_extras`;
  em_oww_sync fills in what is known).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

import em_arbiter
import em_config_types
import em_listen
import em_oww_models
import em_state
import em_wakeverify

log = logging.getLogger("echomuse.multiwake")

KEY = "owwExtraModels"
ENV_CATALOGUE = "PERSONAL_WAKE_WORDS"
# The firmware scores at most this many extras (shadow.MaxExtras): Hey Leo
# plus three personal phrases plus one slot.
MAX_EXTRAS = em_config_types.MAX_EXTRA_MODELS


# ── The catalogue ────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Phrase:
    """One catalogue entry the controller can use (model named, phrase set)."""
    id: str
    phrase: str        # lowercase, as said
    model: str         # classifier stem
    enabled: bool = True
    person: str | None = None


def parse_catalogue(raw) -> list[Phrase]:
    """The catalogue from the option's JSON text (or an already-parsed list).

    Tolerant by entry: an entry with no model or no phrase (Lucas's slot) is
    a placeholder and is skipped, and a malformed one is skipped with a
    warning. Unreadable JSON is an empty catalogue, never an exception: the
    catalogue only names phrases, and a typo in it must not stop the
    controller. Personal wakes still need the checker, which fails closed.
    """
    if raw is None or raw == "":
        return []
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError:
            log.warning(f"{ENV_CATALOGUE} is not JSON — no personal phrases named")
            return []
    if not isinstance(data, list):
        log.warning(f"{ENV_CATALOGUE} is not a JSON list — no personal phrases named")
        return []
    out: list[Phrase] = []
    for item in data:
        if not isinstance(item, Mapping):
            continue
        model, phrase = item.get("model"), item.get("phrase")
        if not isinstance(model, str) or not model.strip():
            continue
        if not isinstance(phrase, str) or not phrase.strip():
            continue
        person = item.get("person")
        out.append(Phrase(
            id=str(item.get("id") or ""),
            phrase=" ".join(phrase.lower().split()),
            model=em_oww_models.prediction_key(model.strip()),
            enabled=item.get("enabled", True) is not False,
            person=person if isinstance(person, str) and person else None,
        ))
    return out


_catalogue: list[Phrase] | None = None


def catalogue() -> list[Phrase]:
    """Process catalogue, read once. Tests set ``_catalogue`` around this."""
    global _catalogue
    if _catalogue is None:
        _catalogue = parse_catalogue(os.environ.get(ENV_CATALOGUE, ""))
        if _catalogue:
            log.info("personal wake phrases: %s", ", ".join(
                f"{p.phrase!r}={p.model}{'' if p.enabled else ' (disabled)'}"
                for p in _catalogue))
    return _catalogue


def entry_for(stem: str) -> Phrase | None:
    for p in catalogue():
        if p.model == stem:
            return p
    return None


# ── owwExtraModels ───────────────────────────────────────────────────────────

def list_fits(value) -> bool:
    return em_config_types.fits(em_config_types.EXTRA_MODELS, value)


def extras_of(config: Mapping | None) -> list[dict]:
    """The config's extras, normalised; [] for none, or for a bad value."""
    value = (config or {}).get(KEY)
    if not list_fits(value):
        return []
    return [{"model": x["model"].strip(), "threshold": float(x["threshold"]),
             "personal": x["personal"]} for x in value]


def stems(extras: Iterable[Mapping]) -> list[str]:
    return [em_oww_models.prediction_key(x["model"]) for x in extras]


# ── What one wake was ────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Wake:
    model: str          # the classifier stem that fired
    primary: bool
    personal: bool
    phrase: str         # lowercase phrase, "" when none is known
    threshold: float | None
    # False: not something this controller told the Echo to listen for, or
    # its catalogue entry is disabled. Such a wake is closed, never served.
    allowed: bool = True

    @property
    def arb_key(self) -> str:
        """Which arbiter contests this wake: "" is the primary's."""
        return "" if self.primary else (self.phrase or self.model)


PRIMARY_UNKNOWN = Wake(model="", primary=True, personal=False, phrase="", threshold=None)

# device_id -> the owwExtraModels list last pushed to it (after hold_extras).
_pushed: dict[str, list[dict]] = {}


def pushed(device_id: str) -> list[dict]:
    return list(_pushed.get(device_id, []))


def classify(device_id: str, primary_model: str, model) -> Wake:
    """What a wake from this Echo was, from what it was last pushed.

    No model (older firmware), or the primary's stem: the primary. A model
    pushed as an extra: that extra. Anything else is a wake the Echo was not
    told to listen for (a push still in flight, a controller restart since):
    not allowed, which closes it — a personal phrase must never be served on
    a guess.
    """
    primary_stem = em_oww_models.prediction_key(primary_model or "")
    stem = model.strip() if isinstance(model, str) else ""
    if not stem or stem == primary_stem:
        return Wake(model=primary_stem, primary=True, personal=False,
                    phrase="", threshold=None)
    entry = entry_for(stem)
    for x in _pushed.get(device_id, []):
        if em_oww_models.prediction_key(x["model"]) == stem:
            personal = bool(x["personal"]) or entry is not None
            return Wake(model=stem, primary=False, personal=personal,
                        phrase=entry.phrase if entry else "",
                        threshold=x["threshold"],
                        allowed=entry is None or entry.enabled)
    return Wake(model=stem, primary=False, personal=True,
                phrase=entry.phrase if entry else "", threshold=None,
                allowed=False)


def classify_event(device, ev: Mapping) -> Wake:
    return classify(getattr(device, "device_id", "") or "",
                    getattr(device, "oww_model", "") or "", ev.get("model"))


def arb_score(wake: Wake, score, threshold) -> float | None:
    """The score a contest compares: the primary's as it always was, an
    extra's relative to its own bar (score / threshold). Its configured bar
    first: `threshold` is the one it cleared, which is the lower barge-in bar
    on an Echo that is playing, and dividing by that would outrank an idle
    Echo that heard the person better."""
    if score is None:
        return None
    if wake.primary:
        return float(score)
    bar = wake.threshold or threshold
    if not bar:
        return float(score)
    return float(score) / float(bar)


def wake_record(wake: Wake, score, threshold, noise_floor) -> dict:
    """`device.last_wake` for this wake. The model is the one that FIRED,
    from the event, never the device's configured primary."""
    rec = {
        "model":       wake.model,
        "score":       round(float(score), 4),
        "threshold":   round(float(threshold), 4),
        "noise_floor": round(float(noise_floor or 0.0), 5),
    }
    if not wake.primary:
        rec["phrase"] = wake.phrase
        rec["personal"] = wake.personal
    return rec


def ha_phrase(wake_info, advertised: str) -> str:
    """`wake_word_phrase` for Home Assistant: the phrase that fired.

    The primary keeps the advertised name (em_oww_models.display_name), which
    is what HA's wake word select compares against. A personal phrase is not
    advertised, so HA uses the satellite's first pipeline for it, the same
    one Hey Leo uses; what the phrase is FOR is home-voice-hub's to read.
    """
    phrase = (wake_info or {}).get("phrase") if isinstance(wake_info, Mapping) else None
    return phrase if isinstance(phrase, str) and phrase else advertised


# ── One arbiter per phrase ───────────────────────────────────────────────────

_arbiters: dict[str, em_arbiter.WakeArbiter] = {}


def arbiter(key: str = "") -> em_arbiter.WakeArbiter:
    """The primary's arbiter for "", else this phrase's own."""
    if not key:
        return em_state.wake_arbiter
    arb = _arbiters.get(key)
    if arb is None:
        arb = _arbiters[key] = em_arbiter.WakeArbiter()
    return arb


def contested_arbiter(phrase: str) -> em_arbiter.WakeArbiter:
    """The arbiter that contested `phrase`, for mark_pipeline_started.

    A personal phrase's own arbiter when it has one, else the primary's
    (the house word, a button turn). Never creates an arbiter.
    """
    arb = _arbiters.get(phrase) if phrase else None
    return arb if arb is not None else em_state.wake_arbiter


def release(device_id: str) -> None:
    """Drop every claim this device holds, whatever the phrase."""
    em_state.wake_arbiter.release(device_id)
    for arb in _arbiters.values():
        arb.release(device_id)


# ── Install before switch ────────────────────────────────────────────────────

# device_id -> classifier stems known present on it at the controller's md5,
# learned this process from an inventory or a verified install. Unknown is
# not present: an extra is listed only once it is known to be there.
_ready: dict[str, set[str]] = {}


def note_present(device_id: str, present: Iterable[str]) -> None:
    _ready.setdefault(device_id, set()).update(present)


def note_inventory(device_id: str, desired, installed: Mapping) -> None:
    """Replace what is known from one successful listing: every desired
    classifier the Echo holds at the controller's md5."""
    have = set()
    for a in desired:
        if getattr(a, "kind", "") != "classifier":
            continue
        got = installed.get(a.name)
        if got is not None and got[0] == a.md5:
            have.add(a.name[: -len(".onnx")])
    _ready[device_id] = have


def forget(device_id: str) -> None:
    _ready.pop(device_id, None)
    _pushed.pop(device_id, None)


def hold_extras(device_id: str, config: dict) -> tuple[dict, list[str]]:
    """`config` with owwExtraModels cut to the extras the Echo is known to
    hold, and the stems held back.

    Every model a pushed config lists is on the Echo at the controller's md5:
    the extras' install-before-switch, entry by entry, so one phrase still
    installing does not hold back another that is ready. The primary is
    em_oww_sync.hold_back_model's. A config without the key is returned
    as it is (a partial push), and records nothing.
    """
    if KEY not in config:
        return config, []
    extras = extras_of(config)
    ready = _ready.get(device_id, set())
    sent, held = [], []
    for x in extras:
        stem = em_oww_models.prediction_key(x["model"])
        (sent if stem in ready else held).append(x if stem in ready else stem)
    _pushed[device_id] = sent
    if held:
        log.info(f"[{device_id}] extra wake word(s) held until installed: {', '.join(held)}")
    return {**config, KEY: sent}, held


def would_change(device_id: str, config: Mapping) -> bool:
    """Whether pushing `config` now would list different extras than the
    Echo was last sent: an extra has become ready since."""
    if KEY not in config:
        return False
    ready = _ready.get(device_id, set())
    now = [x for x in extras_of(config)
           if em_oww_models.prediction_key(x["model"]) in ready]
    return now != _pushed.get(device_id, [])


# device_id -> the held set a catch-up install was last started for, so a
# model the controller cannot supply is tried once per change, not per push.
_attempted: dict[str, frozenset] = {}


def extras_capable(live) -> bool:
    """Firmware that scores owwExtraModels announces `oww_extras`. Older
    firmware ignores the key; nothing is installed for it."""
    return "oww_extras" in (getattr(live, "capabilities", None) or [])


def prepare_push(device_id: str, live, config: dict, *, catch_up: bool = True) -> dict:
    """Every full config push to an Echo goes through here (after the type
    filter): extras it is not known to hold are left off the list, and an
    install is started for them; the config that lists them follows the
    install (em_oww_sync.install_extras_then_push)."""
    config, held = hold_extras(device_id, config)
    if not held or not catch_up or live is None:
        return config
    if not (getattr(live, "oww_shadow_capable", False) and getattr(live, "mic_capable", False)
            and extras_capable(live)):
        return config
    key = frozenset(held)
    if _attempted.get(device_id) == key:
        return config
    _attempted[device_id] = key
    import em_oww_sync  # em_oww_sync imports this module
    import em_tasks
    try:
        em_tasks.spawn(em_oww_sync.install_extras_then_push(device_id, sorted(held)),
                       name=f"extras-{device_id}")
    except RuntimeError:
        _attempted.pop(device_id, None)  # no loop (a test calling it bare)
    return config


# ── Closing a wake that must not be served ───────────────────────────────────

async def closed_unless_allowed(device, session, wake: Wake) -> bool:
    """Close a wake from a classifier this Echo was not told to listen for,
    or whose catalogue entry is disabled. True when it was closed."""
    if wake.allowed:
        return False
    await device.listen_close(session, "unknown_model")
    log.info(f"[{device.device_id}] wake from {wake.model!r} closed — not a phrase in use")
    return True


async def closed_unless_vouched(device, session, wake: Wake, verify) -> bool:
    """Before a stand-down that shows a cue (no Home Assistant): a personal
    phrase waits for its check, and one nobody vouched for is closed with
    nothing shown. True when it was closed. The house word is untouched."""
    if not wake.personal or await em_wakeverify.finish(verify):
        return False
    await device.listen_close(session, "rejected")
    log.info(f"[{device.device_id}] personal wake rejected (no HA either) — silent")
    return True


# ── HV-80: a personal phrase runs Hey Leo's pipeline ─────────────────────────
#
# A personal phrase differs from Hey Leo only in its word, its person's lock
# and what home-voice-hub does with it. Everything here is keyed on the
# wake's `personal` flag (owwExtraModels personal=true, or a catalogue
# entry), never on a phrase or a model name. Hey Leo never reaches it.

ENV_TAIL_MAX = "PERSONAL_TAIL_MAX_MS"
DEFAULT_TAIL_MAX_MS = 600
TAIL_MAX_MS_MAX = 1200
ENV_RING_EARLY = "PERSONAL_RING_EARLY"
ENV_LOG = "EM_PERSONAL_WAKE_LOG"
DEFAULT_LOG = "/share/leo/logs/personal-wake.jsonl"


def tail_max_ms(env: Mapping[str, str] | None = None) -> int:
    """`personal_tail_max_ms`: how far past the crossing a personal wake's
    tail may be cut (A1). 0 is the behaviour before HV-80: no trim at all."""
    env = os.environ if env is None else env
    raw = str(env.get(ENV_TAIL_MAX, "") or "").strip()
    try:
        value = int(raw) if raw else DEFAULT_TAIL_MAX_MS
    except ValueError:
        value = DEFAULT_TAIL_MAX_MS
    return min(TAIL_MAX_MS_MAX, max(0, value))


def ring_early(env: Mapping[str, str] | None = None) -> bool:
    """`personal_ring_early`: light the listening ring at the crossing, as
    the Echo does for Hey Leo (A2). Off is the behaviour before HV-80."""
    env = os.environ if env is None else env
    return str(env.get(ENV_RING_EARLY, "1") or "1").strip().lower() not in (
        "0", "false", "no", "off")


def arm_tail_trim(device, session: int, wake: Wake):
    """Route a personal session's audio through a tail trim (A1), held on
    the device's router under this session so the held backlog and the live
    frames share one state, dropped when the session closes. None (routed as
    ever) for Hey Leo, and for `personal_tail_max_ms` 0."""
    max_ms = tail_max_ms()
    if not wake.personal or max_ms <= 0:
        return None
    trim = em_listen.PersonalTailTrim(
        em_listen.floor_db(getattr(device, "noise_floor", 0.0)), max_ms)
    device.listen_router.set_trim(session, trim)
    return trim


async def post_crossing_audio(router, session: int, wait_s: float, *,
                              poll_s: float = 0.02) -> bytes:
    """Up to 500 ms of a personal wake's session audio after the crossing,
    for its check (A3): returns once frames [4, 4 + 7) are held, the
    session has closed, or `wait_s` has passed, whichever is first. Never
    takes a frame from the router: the turn still gets all of them."""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + max(0.0, wait_s)
    while True:
        frames = router.peek(session)
        lead = em_listen.lead_frames(frames[0]) if frames else 0
        lead = lead or em_listen.PERSONAL_LEAD_FRAMES - 1
        if (len(frames) >= lead + em_listen.POST_CHECK_FRAMES
                or router.is_closed(session) or loop.time() >= deadline):
            return em_listen.post_crossing_pcm(frames)
        await asyncio.sleep(min(poll_s, max(0.0, deadline - loop.time())))


class PersonalWakeRow:
    """One JSON line per personal wake (A4), written once with its decision.
    No audio, no addresses, no tokens: ids, numbers and reasons. Hey Leo's
    wake gets one too, so callers need no guard, and it never writes."""

    def __init__(self, device, ev: Mapping, wake: Wake, ring: str):
        self.t0 = ev.get("arrived")
        self.written = not wake.personal
        self.row = {
            "ts": round(time.time(), 3), "kind": "personal_wake",
            "device": getattr(device, "device_id", "") or "",
            "room": getattr(device, "label", "") or "",
            "id": next((p.id for p in catalogue() if p.model == wake.model), "")
            if wake.personal else "",
            "model": wake.model, "phrase": wake.phrase,
            "score": None if ev.get("score") is None else round(float(ev["score"]), 4),
            "lead_ms_dropped": 0, "tail_ms_dropped": 0, "cut": "off",
            "post_ms": None, "verify_ms": None, "ack_ms": None, "ring": ring,
            "decision": None, "why": None,
        }

    def since_wake_ms(self) -> int | None:
        if self.t0 is None:
            return None
        return int(round((asyncio.get_event_loop().time() - self.t0) * 1000))

    def note_verify(self, task) -> None:
        self.row["verify_ms"] = self.since_wake_ms()
        post = getattr(task, "em_post_ms", None)
        self.row["post_ms"] = post if isinstance(post, int) else None

    def note_ack(self) -> None:
        self.row["ack_ms"] = self.since_wake_ms()

    def note_trim(self, trim) -> None:
        if trim is None:
            return
        self.row["lead_ms_dropped"] = trim.lead_ms
        self.row["tail_ms_dropped"] = trim.dropped_ms
        self.row["cut"] = trim.cut or "pending"

    def write(self, decision: str, why: str = "", path: str | None = None) -> None:
        if self.written:
            return
        self.written = True
        self.row["decision"], self.row["why"] = decision, why or None
        append_row(self.row, os.environ.get(ENV_LOG, DEFAULT_LOG) if path is None else path)


def append_row(record: dict, path: str | None) -> None:
    """em_arbiter.append_decision's pattern: a log line always, the file
    only when its directory exists, and a failed write is a warning."""
    line = json.dumps(record, separators=(",", ":"), default=str)
    log.info("personal-wake %s", line)
    if not path:
        return
    try:
        parent = os.path.dirname(path)
        if parent and not os.path.isdir(parent):
            return
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        em_arbiter.warn_unwritten(log, "personal-wake", path, exc)
