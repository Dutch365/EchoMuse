"""
em_listen.py — private listening: sessions, per-Echo state, capture time
=========================================================================

The controller half of docs/listening.md. An Echo listening privately scores
its own wake word and sends nothing until it fires; a wake opens a numbered
SESSION whose audio arrives on /data as 0x07 frames tagged with that number,
and the controller closes it at end of speech. Everything here is pure, so it
is tested without aiohttp, openwakeword or a socket (tests/test_listen.py).

Three pieces:

- `resolve` — what an Echo is actually doing, from what was configured, what
  the firmware can do and what the Echo last reported. The dashboard's privacy
  statement is built from this and nothing else.
- `SessionRouter` — which session audio may reach a turn. Control and data are
  separate sockets, so a session's first frames can beat its `oww_wake`, and a
  late frame of a closed session can arrive after the controller moved on.
  Untagged audio was routed by a flag, and a frame on the wrong side of a flag
  flip became the start of the next person's command.
- `heard_at` / `CaptureClock` / `DeviceClock` — capture time in the controller's clock,
  so arbitration picks the Echo that heard first rather than the one whose
  message arrived first.
"""

from __future__ import annotations

import array
import base64
import math
import os
import struct
import sys
from collections import deque
from dataclasses import dataclass, field

# The controller's feature, announced on the ack. The device listens privately
# only when it sees this: an older controller acts on a device wake only when
# wake-stream frames are arriving, so a device that went quiet on it is deaf.
FEATURE = "listen_session"

# Controller feature and device capability for the on-device wake clip.
# Same string both ways, as output_chain is: the device sends preRoll only
# when the ack carries it, and announces that it can.
WAKE_PREROLL = "wake_preroll"

# 2s of 16 kHz mono s16le. The device sends 1.52s; anything longer is not a
# clip this protocol defines, and is ignored rather than buffered.
PREROLL_MAX_BYTES = 2 * 16000 * 2

# The device's capability: it CAN listen privately. Whether it IS comes from
# its listen_state report.
CAPABILITY = "oww_local_only"

FRAME_TYPE = 0x07
_HEADER = struct.Struct(">BIH")    # type, session, seq

# How long frames for a session nobody has announced are held, waiting for its
# oww_wake. Covers the control plane lagging the data plane by a retransmit or
# two (#139 measured RTO at 500-800ms) with room to spare; beyond it the wake
# is not coming, and the device's own ack timeout (3s) has closed the session.
PENDING_MAX_S = 3.0
# At most this many unannounced sessions held at once. More means something is
# wrong, and the oldest is dropped rather than growing without bound.
PENDING_MAX_SESSIONS = 4
# Closed ids remembered, so their stragglers are dropped rather than held.
CLOSED_MEMORY = 32

# How long past its window a winning claim is held, so a claim for the same
# utterance that spent seconds in a retransmit still finds it and cedes. A
# fixed hold, not one sized from recent RTTs: those lag the very stall that
# delays a claim. Holding costs nothing, because a claim cedes only if it was
# HEARD within the window of the winner's — a separate wake in another room is
# told apart by its capture time, not by when it arrives. 3s matches the
# Echo's ack timeout, after which a late private wake's session is gone.
MAX_ARB_SLACK_S = 3.0

# How long after a wake was HEARD its claim is held, whenever two or more
# Echoes can claim (em_arbiter.contest). Long enough for every Echo that heard
# the utterance to be counted before one is chosen. Measured 2026-09-24: an
# on-device wake arrived 78ms after capture; a stream-scored one 85ms in
# transit plus 16ms to score, and the stream moves in 80ms frames. In #747's
# data the nearest Echo's claim was heard up to 164ms after the first.
# 250ms covers both with a frame to spare.
#
# Until 2026-10-05 only a MIXED fleet held, because only there did the two
# detection paths reach the arbiter at different speeds. Choosing by loudness
# needs every claim in hand, so every fleet of two or more now holds.
ARB_HOLD_S = 0.25
MIXED_HOLD_S = ARB_HOLD_S   # the name it had while only mixed fleets held

DETECT_DEVICE     = "device"
DETECT_CONTROLLER = "controller"
DETECT_UNKNOWN    = "unknown"


# ── State ────────────────────────────────────────────────────────────────────

STATE_LOCAL      = "local"
STATE_CONTROLLER = "controller"
STATE_DIAGNOSTIC = "diagnostic"
STATE_LEGACY     = "legacy"
STATE_DEGRADED   = "degraded"
STATE_UNKNOWN    = "unknown"


@dataclass(frozen=True)
class ListenView:
    """What an Echo is doing with its microphone, for the dashboard and logs.

    `streams` is True/False, or None when it is not yet known — which the
    dashboard must render as unknown, never as private.
    """
    state:   str
    streams: bool | None
    reason:  str = ""

    @property
    def private(self) -> bool:
        """Session-driven: no wake stream, turns start from device wakes."""
        return self.state in (STATE_LOCAL, STATE_DEGRADED)


def resolve(configured: str, capabilities, reported: str | None,
            reported_reason: str = "") -> ListenView:
    """
    The state in force for one Echo.

    `configured` is the stored owwOnDevice ("on"/"off"/"shadow", already
    normalised). `reported` is the device's last listen_state, None if it has
    not sent one on this connection.
    """
    caps = set(capabilities or ())
    if caps and "mic" not in caps:
        # Every firmware has announced "mic"; one that does not has no
        # microphone it can read (a board whose capture is not supported
        # yet). It neither streams nor listens in any mode, and saying it
        # streams because the mode is "off" would be untrue.
        return ListenView(STATE_DEGRADED, False,
                          reported_reason or "no microphone it can read — speaker only")
    if configured == "off":
        return ListenView(STATE_CONTROLLER, True)
    if configured == "shadow":
        return ListenView(STATE_DIAGNOSTIC, True,
                          "diagnostic: both detectors score a continuous stream")
    # configured == "on"
    if CAPABILITY not in caps:
        # Firmware from before private listening streams in every mode. It is
        # shown streaming, because it is, with the fix named.
        return ListenView(STATE_LEGACY, True,
                          "update the firmware for private listening")
    if reported == "local":
        return ListenView(STATE_LOCAL, False)
    if reported == "degraded":
        return ListenView(STATE_DEGRADED, False,
                          reported_reason or "cannot run its wake word — button only")
    if reported == "stream":
        # The device has not switched yet (a config push in flight). It is
        # streaming now, and saying otherwise would be the one lie this
        # module exists to prevent.
        return ListenView(STATE_UNKNOWN, True, "switching to private listening")
    return ListenView(STATE_UNKNOWN, None, "waiting for the Echo to report")


def detector(view: ListenView, trigger_capable: bool) -> str | None:
    """Where an Echo's wake word is detected, for arbitration; None if it
    cannot wake at all. Not knowing yet is its own answer, so a fleet with
    one undecided Echo holds its claims rather than guessing it is uniform."""
    if view.state == STATE_DEGRADED:
        return None
    if view.state == STATE_LOCAL:
        return DETECT_DEVICE
    if view.state == STATE_LEGACY:
        # "on" against firmware that cannot act is scored here (em_shadow).
        return DETECT_DEVICE if trigger_capable else DETECT_CONTROLLER
    if view.state in (STATE_CONTROLLER, STATE_DIAGNOSTIC):
        return DETECT_CONTROLLER
    return DETECT_UNKNOWN


def arbitration_hold(detectors) -> float:
    """ARB_HOLD_S when two or more Echoes can claim, else 0. `detectors` has
    one entry per Echo, None for one that cannot claim (degraded). How each
    detects no longer matters (Wil, 2026-10-05), only that there is someone
    to wait for."""
    return ARB_HOLD_S if sum(1 for d in detectors if d is not None) > 1 else 0.0


def arbitration_early(env=None) -> float:
    """Seconds a lone claim waits before it is granted.

    EM_ARBITRATION_EARLY_MS, default 80. 0 waits out the whole hold. The
    result is never longer than ARB_HOLD_S. A value that is not a number
    is the default. contest() treats 0 as "no early exit".
    """
    if env is None:
        env = os.environ
    raw = env.get("EM_ARBITRATION_EARLY_MS")
    if raw is None or str(raw).strip() == "":
        ms = 80
    else:
        try:
            ms = int(float(str(raw).strip()))
        except (TypeError, ValueError):
            ms = 80
    ms = min(250, max(0, ms))
    if ms <= 0:
        return 0.0
    return min(ms / 1000.0, ARB_HOLD_S)


def fleet_summary(views) -> dict:
    """Counts for the dashboard's fleet line ("1 of 3 Echoes streams…")."""
    views = list(views)
    return {
        "total":     len(views),
        "streaming": sum(1 for v in views if v.streams is True),
        "private":   sum(1 for v in views if v.streams is False),
        "unknown":   sum(1 for v in views if v.streams is None),
        "degraded":  sum(1 for v in views if v.state == STATE_DEGRADED),
    }


# ── Frames ───────────────────────────────────────────────────────────────────

def tail_discard(is_wakeword: bool, on_session: bool, frames: int) -> int:
    """Frames to drop from the start of a turn as the wake word's tail.

    A stream the controller scored still holds the end of the word. A session
    is trimmed on the Echo (listen.WakeLead), so dropping more removed the
    first word of a command run on from the wake word.
    """
    return frames if is_wakeword and not on_session else 0


def parse_frame(data: bytes) -> tuple[int, int, bytes] | None:
    """(session, seq, pcm) from a 0x07 frame, or None if it is not one."""
    if len(data) < _HEADER.size or data[0] != FRAME_TYPE:
        return None
    _, session, seq = _HEADER.unpack_from(data)
    if session == 0:
        return None
    return session, seq, bytes(data[_HEADER.size:])


def build_frame(session: int, seq: int, pcm: bytes) -> bytes:
    """The inverse of parse_frame; for tests and tools."""
    return _HEADER.pack(FRAME_TYPE, session, seq & 0xFFFF) + pcm


# ── A personal wake's tail (HV-80 A1) ───────────────────────────────────────
#
# A personal phrase's classifier crosses early in its last word, so a session
# opened WakeLead before the crossing starts with "Hey G-" and runs on through
# "-rok". Home Assistant's VAD hears that word, ends the turn on the pause
# after it, and STT comes back empty. Hey Leo crosses at the word's end and is
# not touched here (tail_discard above stays as it is).

# fw listen.Gate.Open starts a session n = ceil(WakeLead / 80ms) = 4 frames
# back from the crossing frame, counting the crossing frame itself
# (start = cross + 1 - n), and silences the first pad = (4 x 80 - 260) ms of
# the first one. Tied to device/internal/listen/listen.go WakeLead (260ms),
# FrameBytes (2560) and frameDur (80ms); change them together.
PERSONAL_LEAD_FRAMES = 4
LEAD_PAD_BYTES = (PERSONAL_LEAD_FRAMES * 80 - 260) * 32
SAMPLE_RATE = 16000
_WIN = SAMPLE_RATE // 100          # 10 ms windows
QUIET_RUN_WINDOWS = 12             # >= 120 ms below floor + 6 dB
DIP_WINDOWS = 3                    # >= 30 ms at least 10 dB under the peak
DIP_DB = 10.0
FLOOR_MARGIN_DB = 6.0
FLOOR_MIN_DB = -60.0
# The audio past the crossing the personal check gets (A3), and the frames
# that holds once the lead is passed: [4, 4 + 7).
POST_CHECK_MS = 500
POST_CHECK_FRAMES = 7


def lead_frames(first: bytes | None) -> int:
    """How many of a session's first frames are lead (before or at the
    crossing), when that is known; 0 when it is not.

    The pad the firmware zeroes is its signature that the whole lead came
    through. With the ring cleared under 260 ms before the wake (start < 0)
    the firmware sends fewer lead frames and no pad, and the controller is
    not told how many: then nothing is dropped as lead, so audio after the
    crossing is never mistaken for it.
    """
    if not first or len(first) < LEAD_PAD_BYTES or any(first[:LEAD_PAD_BYTES]):
        return 0
    return PERSONAL_LEAD_FRAMES


def post_crossing_pcm(frames: list[bytes], max_ms: int = POST_CHECK_MS) -> bytes:
    """Session audio after the crossing, at most `max_ms`, from held frames.

    With the lead unknown, the first PERSONAL_LEAD_FRAMES - 1 frames are
    skipped: the crossing frame is at most that far in, so nothing before
    the crossing (already in the pre-roll) is sent twice.
    """
    if not frames:
        return b""
    skip = lead_frames(frames[0]) or PERSONAL_LEAD_FRAMES - 1
    pcm = b"".join(frames[skip:])
    return pcm[: max(0, max_ms) * SAMPLE_RATE // 1000 * 2 & ~1]


def floor_db(noise_floor) -> float:
    """The trim's floor: twice the Echo's noise floor (RMS 0..1) in dBFS,
    never under FLOOR_MIN_DB."""
    try:
        nf = float(noise_floor or 0.0)
    except (TypeError, ValueError):
        nf = 0.0
    if nf <= 0:
        return FLOOR_MIN_DB
    return max(FLOOR_MIN_DB, 20.0 * math.log10(2.0 * nf))


def _window_db(pcm: bytes) -> float:
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) & ~1])
    if sys.byteorder != "little":
        samples.byteswap()
    if not samples:
        return -120.0
    acc = sum(x * x for x in samples) / len(samples)
    if acc <= 0:
        return -120.0
    return 10.0 * math.log10(acc / (32768.0 * 32768.0))


class PersonalTailTrim:
    """
    Drops a personal wake's lead and the rest of its wake word from the
    session audio, so the turn starts in the quiet after it (HV-80 A1).

    Fed every session frame in order (`feed`), it returns what may reach the
    turn: nothing until the cut is found, then everything from the cut on.
    Frame sizes are kept; a cut inside a frame zeroes the samples before it,
    as the firmware pads its first frame.

    After the lead, the wake word ends at the first 10 ms window under
    floor + 6 dB or 10 dB under the running peak (the "-rok"). The cut is the
    EARLIEST of: the start of the first quiet run (>= 120 ms under
    floor + 6 dB), or the first dip (>= 30 ms 10 dB under that peak). A dip
    before a word is never skipped to reach a later quiet run, or "Hey Grok,
    turn on the lights" would lose "turn". Neither inside `max_ms`: the
    quietest 30 ms inside it. `max_ms` 0 passes everything through untouched.
    """

    def __init__(self, floor: float, max_ms: int, lead_frames: int = PERSONAL_LEAD_FRAMES):
        self.floor = float(floor)
        self.max_ms = max(0, int(max_ms))
        self.max_lead = max(0, int(lead_frames))
        self.cut: str | None = "off" if self.max_ms == 0 else None
        self.lead_ms = 0
        self.dropped_ms = 0
        self._lead_left: int | None = None
        self._held: list[bytes] = []
        self._held_samples = 0
        self._pending = b""          # samples not yet a whole window
        self._db: list[float] = []
        self._peak = -120.0
        self._end: int | None = None
        self._quiet_start: int | None = None
        self._dip_start: int | None = None
        self._dip_found: int | None = None

    @property
    def done(self) -> bool:
        return self.cut is not None

    def feed(self, pcm: bytes) -> bytes:
        return b"".join(self.feed_frames(pcm))

    def feed_frames(self, pcm: bytes) -> list[bytes]:
        """What of the audio so far may pass now, as whole frames."""
        if self.cut is not None and not self._held:
            return [pcm]
        if self._lead_left is None:
            self._lead_left = min(self.max_lead, lead_frames(pcm))
        if self._lead_left > 0:
            self._lead_left -= 1
            self.lead_ms += (len(pcm) // 2) * 1000 // SAMPLE_RATE
            return []
        self._held.append(pcm)
        self._held_samples += len(pcm) // 2
        self._pending += pcm
        while len(self._pending) >= _WIN * 2 and self.cut is None:
            self._step(_window_db(self._pending[: _WIN * 2]))
            self._pending = self._pending[_WIN * 2:]
        if self.cut is None:
            return []
        return self._release()

    def _step(self, db: float) -> None:
        i = len(self._db)
        self._db.append(db)
        quiet_db = self.floor + FLOOR_MARGIN_DB
        cap_w = self.max_ms // 10
        if self._end is None:
            self._peak = max(self._peak, db)
            if db < quiet_db or db <= self._peak - DIP_DB:
                self._end = i
        if self._end is not None:
            quiet = db < quiet_db
            dip = db <= self._peak - DIP_DB
            self._quiet_start = (self._quiet_start if self._quiet_start is not None else i) \
                if quiet else None
            self._dip_start = (self._dip_start if self._dip_start is not None else i) \
                if dip else None
            if self._quiet_start is not None and i - self._quiet_start + 1 >= QUIET_RUN_WINDOWS \
                    and (self._dip_found is None or self._quiet_start <= self._dip_found):
                self._decide(self._quiet_start, "quiet")
                return
            if self._dip_found is None and self._dip_start is not None \
                    and i - self._dip_start + 1 >= DIP_WINDOWS:
                self._dip_found = self._dip_start
            if self._dip_found is not None and (self._quiet_start is None
                                                or self._quiet_start > self._dip_found):
                # No quiet run that began earlier is still open to win.
                self._decide(self._dip_found, "dip")
                return
        if i + 1 >= cap_w:
            if self._dip_found is not None:
                self._decide(self._dip_found, "dip")
            else:
                self._decide(self._quietest(cap_w), "cap")

    def _quietest(self, cap_w: int) -> int:
        span = self._db[:cap_w]
        if len(span) < DIP_WINDOWS:
            return 0
        best, best_at = None, 0
        for j in range(len(span) - DIP_WINDOWS + 1):
            e = sum(10 ** (d / 10.0) for d in span[j:j + DIP_WINDOWS])
            if best is None or e < best:
                best, best_at = e, j
        return best_at

    def _decide(self, window: int, how: str) -> None:
        self.cut = how
        self._cut_sample = window * _WIN
        self.dropped_ms = window * 10

    def _release(self) -> list[bytes]:
        out, at = [], 0
        for pcm in self._held:
            n = len(pcm) // 2
            if at + n <= self._cut_sample:
                pass
            elif at >= self._cut_sample:
                out.append(pcm)
            else:
                keep = bytearray(pcm)
                keep[: (self._cut_sample - at) * 2] = bytes((self._cut_sample - at) * 2)
                out.append(bytes(keep))
            at += n
        self._held, self._pending = [], b""
        return out


# ── Routing ──────────────────────────────────────────────────────────────────

@dataclass
class _Pending:
    first_seen: float
    frames: list = field(default_factory=list)


class SessionRouter:
    """
    Decides which session audio reaches a turn, for one Echo.

    - A frame for the ACTIVE session is delivered.
    - A frame for a session this router has closed is dropped.
    - A frame for a session not yet announced is held (bounded) until its
      wake arrives, then delivered in order ahead of anything newer.

    One active session at a time, because an Echo holds at most one open.
    """

    def __init__(self) -> None:
        self.active: int | None = None
        self._pending: dict[int, _Pending] = {}
        self._closed: list[int] = []
        self._trims: dict[int, PersonalTailTrim] = {}
        self.dropped = 0          # frames discarded: closed or expired

    def frame(self, session: int, pcm: bytes, now: float) -> list[bytes]:
        """Route one frame; returns what to deliver now (0 or 1 chunks)."""
        self._expire(now)
        if session == self.active:
            return self._trimmed(session, [pcm]) if self._trims else [pcm]
        if session in self._closed:
            self.dropped += 1
            return []
        p = self._pending.get(session)
        if p is None:
            if len(self._pending) >= PENDING_MAX_SESSIONS:
                oldest = min(self._pending, key=lambda s: self._pending[s].first_seen)
                self.dropped += len(self._pending.pop(oldest).frames)
            p = self._pending[session] = _Pending(first_seen=now)
        p.frames.append(pcm)
        return []

    def open(self, session: int, now: float) -> list[bytes]:
        """Make `session` active; returns its held frames, oldest first.

        Any previously active session is closed: the Echo has moved on, so
        its stragglers belong to nobody.
        """
        self._expire(now)
        if self.active is not None and self.active != session:
            self._remember_closed(self.active)
            self._trims.pop(self.active, None)
        self.active = session
        p = self._pending.pop(session, None)
        frames = p.frames if p else []
        return self._trimmed(session, frames) if self._trims else frames

    def close(self, session: int | None = None) -> int | None:
        """Close `session` (or the active one). Returns what was closed."""
        target = self.active if session is None else session
        if target is None:
            return None
        if target == self.active:
            self.active = None
        self._trims.pop(target, None)
        p = self._pending.pop(target, None)
        if p:
            self.dropped += len(p.frames)
        self._remember_closed(target)
        return target

    def peek(self, session: int) -> list[bytes]:
        """The frames held for a session not yet opened, oldest first, left
        where they are (HV-80 A3: the personal check reads past the crossing
        while the session still waits for its accept). [] when none."""
        p = self._pending.get(session)
        return list(p.frames) if p else []

    def set_trim(self, session: int, trim: "PersonalTailTrim") -> None:
        """Pass `session`'s frames through `trim` from now on: the held ones
        at `open`, the live ones in `frame`, one state for both. Dropped
        when the session closes. A session with no trim is routed as ever."""
        self._trims[session] = trim

    def trim_of(self, session: int) -> "PersonalTailTrim | None":
        return self._trims.get(session)

    def _trimmed(self, session: int, frames: list[bytes]) -> list[bytes]:
        trim = self._trims.get(session)
        if trim is None:
            return frames
        out: list[bytes] = []
        for pcm in frames:
            out.extend(trim.feed_frames(pcm))
        return out

    def is_closed(self, session: int) -> bool:
        """True if `session` has ended, here or on the Echo."""
        return session in self._closed

    def reset(self) -> None:
        """A new connection: nothing from the old one is routable."""
        self.__init__()

    def _remember_closed(self, session: int) -> None:
        if session in self._closed:
            return
        self._closed.append(session)
        if len(self._closed) > CLOSED_MEMORY:
            del self._closed[0]

    def _expire(self, now: float) -> None:
        for s in [s for s, p in self._pending.items()
                  if now - p.first_seen > PENDING_MAX_S]:
            self.dropped += len(self._pending.pop(s).frames)
            self._trims.pop(s, None)
            self._remember_closed(s)


# ── Capture time ─────────────────────────────────────────────────────────────

def heard_at(arrived: float, age_ms, srtt_ms) -> float:
    """
    When the wake's audio was captured, in the controller's clock.

    `age_ms` is how long before sending the device captured it (0 for a wake
    the controller scored itself); half the smoothed RTT estimates the one-way
    delay. Both absent reads as "heard on arrival", which is exactly what the
    arbiter assumed before this existed — degrade to old behaviour, never to a
    guess.
    """
    age = max(0.0, float(age_ms or 0)) / 1000.0
    one_way = max(0.0, float(srtt_ms or 0)) / 2000.0
    return arrived - age - one_way


class Frame(bytes):
    """
    Stream mic audio stamped with when it arrived and when it was captured,
    both in the loop's clock.

    A controller-scored wake is heard when its frame was CAPTURED — not when
    inference on it finished, and not when it arrived. The first put every
    frame's wait in mic_queue (up to 5s) and the executor into arbitration
    against Echoes that report their own capture age; the second put the
    link's retransmits there. A bytes subclass, so every other reader of the
    queues is unchanged.
    """

    def __new__(cls, data: bytes, arrived: float, captured: float | None = None):
        f = super().__new__(cls, data)
        f.arrived = arrived
        f.captured = arrived if captured is None else captured
        return f


class CaptureClock:
    """
    When each frame of an Echo's continuous mic stream was captured, in the
    controller's clock, whatever the link did to it on the way.

    Frame n of the ungated wake stream was captured n × 80ms after the
    stream began: the Echo sends every frame, silence included. So
    `arrived − n × 80ms` is the stream's start plus that frame's transit
    delay, and the smallest value seen is the start plus the least delay
    any frame had. Retransmits only ever make frames later, so they cannot
    drag that minimum; a frame held a second in TCP is still dated to when
    it was captured.

    The minimum is over a sliding window, so it follows the Echo's sample
    clock drifting against ours (~345ppm measured, ~10ms over the window).
    Sequence numbers restart with each stream; a restart resets the clock.
    """

    FRAME_S = 0.08
    WINDOW_S = 30.0

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._last: int | None = None   # last raw u16 sequence
        self._n = 0                     # frames since the stream began
        self._mins: deque[tuple[float, float]] = deque()   # (arrived, offset), offsets increasing

    def observe(self, seq: int, arrived: float) -> float:
        """Record a frame; return when it was captured (≤ `arrived`)."""
        if self._last is not None:
            step = (seq - self._last) & 0xFFFF
            # 0 or a jump backwards (a huge step) is a new stream from 0.
            if step == 0 or step > 0x8000:
                self.reset()
            else:
                self._n += step
        if self._last is None:
            self._n = 0
        self._last = seq
        offset = arrived - self._n * self.FRAME_S
        while self._mins and self._mins[-1][1] >= offset:
            self._mins.pop()
        self._mins.append((arrived, offset))
        while arrived - self._mins[0][0] > self.WINDOW_S:
            self._mins.popleft()
        captured = self._mins[0][1] + self._n * self.FRAME_S
        return max(arrived - MAX_ARB_SLACK_S, min(arrived, captured))


# The wake scorer skips audio that has waited this long in mic_queue, keeping
# only what arrived in the last SCORING_KEEP_S (#946). The queue holds 64
# frames (5.12s) and drops the OLDEST when full, so once one hiccup filled it
# a scorer running only just faster than real time never caught up, and every
# wake was scored ~5s late until a turn drained the queue. Scoring it late
# buys nothing: a turn drains the backlog before it listens, so the command
# that followed a late wake was gone anyway, and a late claim loses
# arbitration to an Echo that was not behind.
SCORING_MAX_LAG_S = 1.0
SCORING_KEEP_S = 0.5


def skip_backlog(q, item, now: float):
    """
    Skip stale audio in the wake scorer's queue: `(next item, frames dropped)`.

    `item` was just taken from `q`. If it is stamped audio that waited more
    than SCORING_MAX_LAG_S, it and the queued frames that arrived before
    `now - SCORING_KEEP_S` are dropped, and the first item that is fresh, or
    is not stamped audio (a stream boundary the loop must still read), is
    returned in its place; None if that emptied the queue. Otherwise `item`
    comes back with 0 dropped.
    """
    if now - getattr(item, "arrived", now) <= SCORING_MAX_LAG_S:
        return item, 0
    dropped = 1
    while not q.empty():
        item = q.get_nowait()
        if now - getattr(item, "arrived", now) <= SCORING_KEEP_S:
            return item, dropped
        dropped += 1
    return None, dropped


class BacklogLog:
    """What the scorer skipped, reported at most once per `every_s`: a scorer
    that cannot keep up skips about once a second."""

    def __init__(self, every_s: float = 30.0) -> None:
        self.every_s = every_s
        self._frames = 0
        self._at = -1e9

    def add(self, frames: int, now: float) -> str | None:
        self._frames += frames
        if now - self._at < self.every_s:
            return None
        msg = (f"wake scoring fell behind — skipped {self._frames} stale "
               f"frames ({self._frames * CaptureClock.FRAME_S:.1f}s of audio)")
        self._at, self._frames = now, 0
        return msg


def arrival(payload, default: float) -> float:
    """When `payload` arrived; `default` for audio that was never stamped."""
    return getattr(payload, "arrived", default)


def captured(payload, default: float) -> float:
    """When `payload` was captured; `default` for audio never stamped."""
    return getattr(payload, "captured", default)


class DeviceClock:
    """
    An Echo's monotonic clock mapped onto ours, from the pings we already send.

    Each reply carries the Echo's monotonic time (`mono`, ms) when it answered,
    which lies between our send and our receipt; the midpoint is off by at
    most half that round trip. So the sample with the SMALLEST round trip in a
    sliding window is the best one, the rule NTP uses: a retransmit only ever
    lengthens a round trip, so it is never chosen. Two minutes of 5s pings is
    24 chances for one clean exchange, and short enough that the two clocks
    drifting apart costs milliseconds.
    """

    WINDOW_S = 120.0

    def __init__(self) -> None:
        self._best: deque[tuple[float, float, float]] = deque()   # (received, rtt, offset), rtt increasing

    def add(self, sent: float, received: float, device_ms) -> None:
        try:
            dev = float(device_ms) / 1000.0
        except (TypeError, ValueError):
            return
        rtt = received - sent
        if rtt < 0:
            return
        offset = (sent + received) / 2 - dev
        while self._best and self._best[-1][1] >= rtt:
            self._best.pop()
        self._best.append((received, rtt, offset))
        while received - self._best[0][0] > self.WINDOW_S:
            self._best.popleft()

    def to_local(self, device_ms, arrived: float) -> float | None:
        """When device time `device_ms` was, in our clock; None if unknown.
        Never after `arrived`, and never more than the hold before it."""
        if not self._best or device_ms is None:
            return None
        try:
            t = float(device_ms) / 1000.0 + self._best[0][2]
        except (TypeError, ValueError):
            return None
        return max(arrived - MAX_ARB_SLACK_S, min(arrived, t))


class RttEstimator:
    """TCP's smoothed RTT and variance (RFC 6298), per Echo, in ms."""

    def __init__(self) -> None:
        self.srtt: float | None = None
        self.rttvar: float = 0.0

    def add(self, rtt_ms: float) -> None:
        r = float(rtt_ms)
        if self.srtt is None:
            self.srtt, self.rttvar = r, r / 2
            return
        self.rttvar = 0.75 * self.rttvar + 0.25 * abs(self.srtt - r)
        self.srtt = 0.875 * self.srtt + 0.125 * r

    @property
    def rto(self) -> float | None:
        if self.srtt is None:
            return None
        return self.srtt + 4 * self.rttvar


# ── Wakes ────────────────────────────────────────────────────────────────────

def parse_wake(msg: dict, arrived: float) -> dict | None:
    """
    A session-bearing oww_wake, validated. None if it cannot be acted on.

    `age_ms` is how long before sending the device captured the wake word's
    last frame; `floor` is its room noise floor (RMS 0..1), which the
    controller can no longer measure from a stream it does not receive.
    """
    try:
        session = int(msg["session"])
        score = float(msg["score"])
    except (KeyError, TypeError, ValueError):
        return None
    if not 0 < session <= 0xFFFFFFFF:
        return None
    def _num(key, default=None):
        try:
            v = msg.get(key)
            return default if v is None else float(v)
        except (TypeError, ValueError):
            return default
    age = _num("ageMs", 0.0)
    return {
        "captured_mono": _num("capturedMono"),
        "session":   session,
        "score":     score,
        "threshold": _num("threshold"),
        "age_ms":    int(max(0.0, age)),
        "floor":     _num("floor"),
        # dBFS, mic gain removed (em_wakelevel); absent on older firmware.
        "level":     _num("level"),
        "peak":      _num("peak"),
        "barge":     bool(msg.get("barge")),
        "arrived":   arrived,
        # PCM the Echo scored, or None. Older firmware omits the field.
        "preroll":   decode_preroll(msg.get("preRoll")),
        # The classifier stem that won (HV-63); None is the primary.
        "model":     msg["model"] if isinstance(msg.get("model"), str) else None,
    }


def preroll_ms(pcm: bytes | None) -> int:
    """Length of a 16 kHz mono s16le clip, in milliseconds. Absent is 0."""
    if not pcm:
        return 0
    return (len(pcm) // 2) * 1000 // 16000


def decode_preroll(value) -> bytes | None:
    """Raw 16 kHz mono s16le from an oww_wake ``preRoll``, or None.

    Absent, empty, and unusable are the same answer: there is no clip, and
    the wake itself still stands. A clip that is not even-length PCM, or
    longer than :data:`PREROLL_MAX_BYTES`, is unusable — truncating it would
    hand the checker a word cut in a place the device did not choose.
    """
    if value is None or value == "":
        return None
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
    elif isinstance(value, str):
        try:
            raw = base64.b64decode(value, validate=True)
        except Exception:
            return None
    else:
        return None
    if len(raw) < 2 or len(raw) % 2 or len(raw) > PREROLL_MAX_BYTES:
        return None
    return raw
