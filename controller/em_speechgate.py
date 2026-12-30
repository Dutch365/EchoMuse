"""
Speech gate — a voice turn's audio reaches Home Assistant only once somebody
is actually speaking.

Why: Whisper does not return nothing for non-speech. A wake with nobody
talking after it — a false wake over music, or a person who changed their
mind — streamed ducked-music residue to HA, whose VAD engaged on it, and
Whisper transcribed it as "Thank you. Thank you." The assistant then answered
("you're very welcome") a question nobody asked. Measured 2026-09-22 on VVV:
four such turns in eight minutes over music.

HA's own VAD cannot be the gate, because it is what engaged. The RMS check
in `_stream_mic_audio` cannot either: residue is by definition above the
room's floor. Silero VAD separates the two cleanly on the recordings we have
— every real utterance peaked 0.72-1.00, both silent turns 0.02-0.03 — and
costs ~0.4ms per 80ms frame. The model ships inside openwakeword, which the
controller already carries, so nothing new is distributed.

The gate HOLDS audio rather than dropping it. Once a frame scores at the
threshold, everything held is released in order ahead of it, so HA receives
exactly the stream it would have received ungated, only later. That matters:
HA's microVAD spends its first 760ms returning a -1 sentinel, and trimming
the lead-in to a short preroll would eat the start of short commands ("stop")
— the failure `ha_vad_stalled_verdict` exists for. If the gate never opens,
nothing is sent and the turn ends on the ordinary no-speech timeout.

Lives on the controller, not the device, so it covers both listening modes,
every trigger (wake, button, follow-up) and any board built against the wire
spec. Privacy is unaffected: this runs after the Echo's own gate has opened.

Two upstream fixes (#1445, #1448) run only on the Dots named in the add-on
option speech_gate_fixes_devices (HV-474, `in_trial`); empty, the default, is
no Dot, and every other Dot is scored, gated and logged as it always was.

1. Two ways of scoring, chosen per turn by `scoring_for`. Whispers sit right
   at the bar of the way the numbers above came from: upstream measured 23 of
   30 passing at 1 m, against 30 of 30 scored the way Silero is normally run.
   That way also passes more ducked-music residue, so it is used only when the
   Echo was silent.
2. A private wake's session starts before the wake word has quite ended, so
   the Echo has the start of a command run on from it. That tail is speech,
   and opened the gate with nobody talking after it: upstream, 10 of 44 silent
   wakes, all by the fourth frame. Those frames are held like any other but
   cannot open it (`tail_frames`). The score then takes a few frames to fade,
   so for those the bar is TAIL_THRESHOLD. Neither kind counts toward a near
   miss: a fading tail scores 0.3-0.6, which is what a near miss looks like.

Fails open. Without the model the turn streams exactly as before.

`SpeechGate` is pure and tested; `Silero` needs onnxruntime and is not.
"""

from __future__ import annotations

import logging
import math
import os
import threading
from collections import deque

import numpy as np

log = logging.getLogger("echomuse")

# Silero's usual operating point. Speech measured 0.72-1.00, non-speech
# 0.02-0.03, so this is not a tight call on the data we have. Add-on
# option speech_gate_threshold, EM_SPEECH_GATE_THRESHOLD, and per-Dot
# speechGateThreshold move it inside GATE_LO..GATE_HI. 0.5 is the default.
THRESHOLD = 0.5
GATE_LO = 0.2
GATE_HI = 0.8

# A wake the second-stage checker explicitly accepted, whose best Silero
# score reached this and still sat under the threshold, is sent anyway.
# Field scores of 0.26-0.47 included real wakes the checker scored 0.83-0.98.
# Below this the gate still holds: the verifier's accept is not a reason to
# forward a turn that never sounded like speech.
NEAR_MISS = 0.25

# Bound on held audio. The no-speech timeout ends a turn after 5s of audio
# with no speech, so this is only reached if that stops being true; keeping
# the newest audio is right then, since speech onset is at the end.
MAX_HOLD_S = 8.0
FRAME_S = 0.08

# RESIDUE: 640 samples (40ms) per model call, two per 80ms frame. The frame's
# probability is their mean, which is how openwakeword's wrapper scores and
# what the thresholds above were measured with.
CHUNK = 640
# QUIET: the 512 samples Silero is trained on, the frame scoring as its best
# chunk. Frames are not a whole number of these, so the rest is carried over.
QUIET_CHUNK = 512
RESIDUE, QUIET = "residue", "quiet"
# Silero misses speech that is quiet in absolute terms (upstream, 2026-12-26:
# whispers at about -45 dBFS in a room at -54 opened 14 of 20 as they were and
# 20 with 6 dB added). So a QUIET turn is scored as if its room sat at
# QUIET_FLOOR_DBFS, against the floor the Echo reports. Following the room
# matters: 6 dB in one at -39 opened on its own noise. Only what is scored is
# raised, never what HA is sent.
QUIET_FLOOR_DBFS = -45.0
QUIET_GAIN_MAX_DB = 6.0
# How long after the Echo last spoke its own sound may still be in the room
# and in the echo canceller. Generous: a whispered follow-up straight after a
# reply is judged as it always was.
SETTLE_S = 2.0
# Frames of a private wake's turn that cannot open the gate: listen.WakeLead
# (260ms) in 80ms frames. Upstream, none of 44 silent wakes opened with 4 and
# all 60 one-breath commands still did; at 12, three were lost.
WAKE_TAIL_FRAMES = 4
# And while the tail's score fades, the next frames need more: live, a silent
# wake opened at 0.63 on the fifth frame, where a one-breath "stop" scored
# 0.98 or more.
TAIL_FADE_FRAMES = 4
TAIL_THRESHOLD = 0.8

# The Dots that get both fixes: ids or labels, comma-separated. Add-on option
# speech_gate_fixes_devices.
ENV_FIXES_DEVICES = "EM_SPEECH_GATE_FIXES_DEVICES"


def fixes_devices(env=None) -> frozenset[str]:
    """The trial Dots as typed, trimmed and case-folded. Empty is none."""
    raw = _env_raw(env, ENV_FIXES_DEVICES)
    names = (part.strip().casefold() for part in str(raw or "").split(","))
    return frozenset(name for name in names if name)


def in_trial(device, label: str = "", env=None) -> bool:
    """Whether this Dot gets the fixes: its whole id or its whole label is
    listed. Never a part of either, and there is no wildcard."""
    ids = (getattr(device, "device_id", ""), label)
    return any(str(i or "").strip().casefold() in fixes_devices(env) for i in ids)


def scoring_for(*, playing: bool, since_spoke_s: float | None) -> str:
    """How to score a turn: QUIET only when the Echo was making no sound.
    `playing` is music from any source, or a reply still sounding;
    `since_spoke_s` is None if it has not spoken since it connected."""
    if playing or (since_spoke_s is not None and since_spoke_s < SETTLE_S):
        return RESIDUE
    return QUIET


def gain_for(scoring: str, noise_floor: float) -> float:
    """Linear gain on what Silero hears. `noise_floor` is the room's RMS, 0..1;
    0 is not measured yet, which gets none."""
    if scoring != QUIET or noise_floor <= 0:
        return 1.0
    db = QUIET_FLOOR_DBFS - 20 * math.log10(noise_floor)
    return 10 ** (min(max(db, 0.0), QUIET_GAIN_MAX_DB) / 20)


def tail_frames(session: int | None, trimmed: bool = False) -> int:
    """Frames at the start of a turn that may be the wake word. `session` is
    the one the Echo opened on its own wake, a barge-in's included; None is a
    wake scored here, whose tail is dropped (em_listen.tail_discard), or a
    button or follow-up, which has none. `trimmed` is a personal wake whose
    word em_listen.PersonalTailTrim already cuts off: its turn starts at the
    command, and skipping there would skip the command."""
    return WAKE_TAIL_FRAMES if session is not None and not trimmed else 0


class SpeechGate:
    """Holds a turn's frames until one scores as speech, then passes all."""

    def __init__(self, threshold: float = THRESHOLD, max_hold_s: float = MAX_HOLD_S,
                 near_miss: bool = False, skip: int = 0, scored: str = ""):
        self.threshold = threshold
        self.skip = skip         # first frames held but never opening it
        self.scored = scored     # how a trial turn is scored; "" is no trial
        self._near_peak = 0.0    # `peak` without the wake tail and its fade
        self.near_miss = near_miss
        self.near_miss_sent = False
        self._held: deque[bytes] = deque(maxlen=max(1, int(max_hold_s / FRAME_S)))
        self.open = False
        self.peak = 0.0          # highest probability seen while held
        self.frames_seen = 0
        self.opened_at = -1      # frame index that opened it, -1 if never
        self.dropped = 0         # frames pushed out of a full hold

    def push(self, frame: bytes, prob: float) -> list[bytes]:
        """Take one frame and its speech probability; return what may be sent."""
        self.frames_seen += 1
        if self.open:
            return [frame]
        tail = self.frames_seen <= self.skip
        fading = self.skip > 0 and self.frames_seen <= self.skip + TAIL_FADE_FRAMES
        if not tail:
            self.peak = max(self.peak, prob)
        if not fading:
            self._near_peak = max(self._near_peak, prob)
        if len(self._held) == self._held.maxlen:
            self.dropped += 1
        self._held.append(frame)
        if tail:
            return []
        if prob >= (max(self.threshold, TAIL_THRESHOLD) if fading else self.threshold):
            return self._release()
        if (self.near_miss and NEAR_MISS <= self._near_peak < self.threshold):
            self.near_miss_sent = True
            log.info(f"gate near-miss sent {self._near_peak:.2f}")
            return self._release()
        return []

    def _release(self) -> list[bytes]:
        self.open = True
        self.opened_at = self.frames_seen - 1
        out = list(self._held)
        self._held.clear()
        return out

    def summary(self) -> str:
        """One clause for the turn log: what the gate did."""
        if self.open:
            return (f"opened at frame {self.opened_at} "
                    f"(+{self.opened_at * FRAME_S * 1000:.0f}ms)")
        # Only a wake tail's fade can score over the threshold and still hold.
        bar = self.threshold if self.peak < self.threshold else TAIL_THRESHOLD
        return (f"never opened: {self.frames_seen} frames held, "
                f"peak {self.peak:.2f} < {bar:.2f}, nothing sent to HA")

    def note(self) -> str:
        """What a trial turn's log line adds (HV-474); "" on any other Dot."""
        if not self.scored:
            return ""
        return (f" [trial {self.scored} tail_skip={self.skip} "
                f"near_miss={'sent' if self.near_miss_sent else 'no'}]")


_lock = threading.Lock()
_session = None
_load_failed = False


def _model_path() -> str | None:
    override = os.environ.get("SPEECH_GATE_MODEL")
    if override:
        return override
    # Located, never imported: see em_oww_models.resources_dir.
    import em_oww_models
    d = em_oww_models.resources_dir()
    return str(d / "silero_vad.onnx") if d else None


def _get_session():
    """The shared inference session, loaded once. None if unavailable."""
    global _session, _load_failed
    with _lock:
        if _session is not None or _load_failed:
            return _session
        path = _model_path()
        try:
            import onnxruntime as ort
            opts = ort.SessionOptions()
            opts.inter_op_num_threads = 1
            opts.intra_op_num_threads = 1
            _session = ort.InferenceSession(path, sess_options=opts,
                                            providers=["CPUExecutionProvider"])
            log.info(f"Speech gate: Silero VAD loaded ({path})")
        except Exception as e:
            _load_failed = True
            log.warning(f"Speech gate unavailable ({e}) — turns stream ungated")
        return _session


class Silero:
    """Per-turn Silero state over the shared session. Not thread-safe: one
    turn scores its frames in order, one at a time."""

    def __init__(self, session, scoring: str = RESIDUE, gain: float = 1.0,
                 trial: bool = False):
        self._sess = session
        self.scoring = scoring
        self.gain = gain
        self.trial = trial       # made for a trial Dot: gate_for skips its tail
        self._chunk = QUIET_CHUNK if scoring == QUIET else CHUNK
        self._rest = np.zeros(0, dtype=np.float32)
        self._h = np.zeros((2, 1, 64), dtype=np.float32)
        self._c = np.zeros((2, 1, 64), dtype=np.float32)
        self._sr = np.array(16000, dtype=np.int64)

    def prob(self, frame: bytes) -> float:
        x = np.frombuffer(frame, dtype=np.int16).astype(np.float32) / 32767.0
        if self.gain != 1.0:
            x = np.clip(x * self.gain, -1.0, 1.0)
        if self.scoring == QUIET:
            x = np.concatenate([self._rest, x])
            self._rest = x[len(x) - len(x) % self._chunk:]
        ps = []
        for i in range(0, len(x) - self._chunk + 1, self._chunk):
            out, self._h, self._c = self._sess.run(
                None, {"input": x[None, i:i + self._chunk], "h": self._h,
                       "c": self._c, "sr": self._sr})
            ps.append(float(out[0][0]))
        if not ps:
            return 0.0
        return max(ps) if self.scoring == QUIET else float(np.mean(ps))


def new_turn(scoring: str = RESIDUE, noise_floor: float = 0.0,
             trial: bool = False) -> Silero | None:
    """A scorer for one turn, or None if the model is unavailable. With no
    arguments it scores as it always has (every Dot outside the trial, and
    speech over a ringing timer)."""
    sess = _get_session()
    if sess is None:
        return None
    return Silero(sess, scoring, gain_for(scoring, noise_floor), trial)


def scorer_for(device, label: str = "") -> Silero | None:
    """The turn's scorer: how it is scored depends on the Echo's own sound on
    a trial Dot, and on nothing anywhere else."""
    if not in_trial(device, label):
        return new_turn()
    return new_turn(device.speech_scoring(), device.noise_floor, True)


def clamp_threshold(raw, default: float = THRESHOLD) -> float:
    """A speech-gate score inside GATE_LO..GATE_HI, or `default`."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if value != value:  # NaN
        return default
    return min(GATE_HI, max(GATE_LO, value))


def apply(device, config) -> None:
    """Copy speechGateThreshold onto the device. Registration and a live push."""
    device.speech_gate_threshold = clamp_threshold(
        (config or {}).get("speechGateThreshold", THRESHOLD))


def threshold_for(device) -> float:
    """The gate score for this turn.

    `adaptive_gate_threshold`, when set, is one step lower after an explicit
    verifier accept on a quiet wake. Unset, the stored speech-gate score is
    what the turn has always used.
    """
    override = getattr(device, "adaptive_gate_threshold", None)
    if override is not None:
        return clamp_threshold(override)
    return clamp_threshold(getattr(device, "speech_gate_threshold", THRESHOLD))


def _env_raw(env, name):
    if env is None:
        env = os.environ
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return None
    return raw


def overlay(cfg, env=None):
    """EM_SPEECH_GATE_THRESHOLD on top of a fleet config dict.

    Unset leaves the stored value. A set value always wins, including one
    that cannot be parsed: that one is the default, so a bad option cannot
    freeze a previous score in place.
    """
    raw = _env_raw(env, "EM_SPEECH_GATE_THRESHOLD")
    if raw is None:
        return cfg
    out = dict(cfg)
    out["speechGateThreshold"] = clamp_threshold(raw)
    return out


def gate_for(device, vad):
    """The turn's gate, or None when Silero itself is unavailable.

    The verifier's explicit accept is consumed either way, so a turn that
    streams ungated cannot leave it for the next one. `near_miss` is that
    accept and nothing else: a disabled checker, a timeout, and a reject
    all leave it false, which is today's hold-until-0.5.
    """
    import em_wakeverify
    device_id = getattr(device, "device_id", "") or ""
    near = em_wakeverify.consume_accept(device_id)
    if vad is None:
        return None
    if not getattr(vad, "trial", False):
        return SpeechGate(threshold=threshold_for(device), near_miss=near)
    session = device.listen_session
    trimmed = session is not None and device.listen_router.trim_of(session) is not None
    return SpeechGate(threshold=threshold_for(device), near_miss=near,
                      skip=tail_frames(session, trimmed),
                      scored=f"scoring={vad.scoring} gain=x{vad.gain:.1f}")
