"""
Silent-mic watchdog for the listening phase of a voice turn (HV-317).

A Dot can stop capturing mid-turn while still saying it is listening:
upstream #1396 is the firmware's ALSA capture giving up, after which the Dot
streams nothing until its stream is restarted. The wake-stream watchdog in
em_controller (#299 ladder) cannot see it during a turn: it watches mic_queue
and stands down while `oww_paused` is set, which is exactly while a turn is
listening, because frames then route to voice_queue.

Before this, such a turn still ended, but as the wrong thing. Frames that stop
before any speech ran into the no-speech verdict, which is measured from the
first frame on the assumption that the stream kept coming: a Dot that went
deaf one second in was recorded `no_speech` ("nobody spoke") after the user
may have spoken for four seconds into a dead mic. No warning, no device-log
line, and the label pointed away from the fault.

This module is the policy only, pure and clock-injected so it can be tested
without a loop. `_stream_mic_audio` is the one caller, which limits it to the
listening phase by construction: thinking, TTS, playback, announcements and
idle never run that loop.

What it measures: time since the turn's stream last delivered a frame,
counted from the start of listening when none has arrived yet. Two answers:

  - `stalled()`: frames have been missing for STALL_S. The no-speech verdict
    is HELD while this is true, because it would be judging audio that never
    arrived. On a jittery but healthy link the frames resume, the hold ends,
    and no-speech decides on the audio that came late — so the only cost is
    a turn that was going to end no_speech ending a little later.
  - `check()`: frames have been missing for SILENT_S. That is a dead stream;
    the caller ends the turn as `mic_silent`.

Only the UNGATED continuous stream is judged. It sends every 80ms, silence
included (the invariant the #299 watchdog relies on), so a gap means the
stream died, not that the room went quiet. Everything else stands down
(`stands_down`) and then neither answer is ever true, so those turns behave
exactly as before.

Speech state is not a condition: the same gap rule applies before and after
speech starts. In practice a stream that dies mid-utterance rarely reaches
SILENT_S, because the trail cutoff ends the listening phase ~0.9s after the
last confident frame and a gap that short is inside measured network jitter,
so it cannot be told from the user stopping. That turn usually ends as an
ordinary endpoint, as before; the repair below still runs, and the #299
ladder catches a stream that stays dead.

Not judged, on purpose:
  - Exact digital silence (frames that arrive but are all zero). Hardware
    mute produces zero-filled frames on a live stream, so zeros cannot mean
    "deaf" without false alarms. Missing frames are unambiguous; zeros are
    not.

Recovery is ending the turn: teardown aborts HA's run (no truncated command
reaches HA, nothing waits 30s for a reply), the voice lock is released, and
every turn on the ungated stream finishes with `_run_voice_locked`'s
mic_stop followed by the wake listener's defensive mic_start — the same pair
the #299 ladder escalates to. If that does not revive the Dot, the ladder
resumes on mic_queue as soon as `oww_paused` clears. No new repair path, and
nothing here sends anything to the device.
"""

from __future__ import annotations

from collections import deque

# Gap that counts as a dead stream. Frames arrive every 80ms, so this is ~60
# frame periods. The worst link stalls measured on this fleet are RTT
# excursions of 1.1-2.6s (TCP retransmission on a lossy link, #139 in
# docs/history/controller.md); 5s is about twice the worst. It equals
# em_turnclock.FIRST_AUDIO_GRACE / NO_SPEECH_TIMEOUT, so a deaf turn ends no
# later than a quiet one would have (plus CONFIRM_S and one 1s poll).
SILENT_S = 5.0

# Frames missing this long hold the no-speech verdict (see stalled()). Twelve
# frame periods: more than ordinary batching, less than the stalls above.
STALL_S = 1.0

# The gap must still be there on a check at least this long after it was
# first seen. A controller event-loop stall delays handle_data and this
# check alike; on wake-up the check can run before the frames sitting in the
# socket are queued, and would see a gap that is the controller's own, not
# the Dot's. One more pass of the caller's 1s queue wait drains them first.
CONFIRM_S = 0.5

# A data connection replaced mid-turn gets this long to deliver before its
# silence counts, measured from the connection rather than the last frame.
# Shorter than em_controller.FRESH_CONN_GRACE_S (30s), which is longer than a
# whole listening phase and would mean "never" here; today's firmware does
# not resume the turn stream after a redial (upstream #1397), so a reconnect
# mid-listen that stays silent is itself a deaf turn worth ending.
FRESH_LINK_GRACE_S = 8.0

# Rate limit. Ending a turn cannot loop by itself (a new turn needs a wake or
# a press), but a detector that trips on turn after turn is either a Dot that
# needs a reboot or a false positive, and in neither case should it keep
# cutting turns short. Past MAX_TRIPS within WINDOW_S the watchdog stands down
# for that device — its turns get exactly the pre-HV-317 behaviour — until the
# oldest trip ages out.
MAX_TRIPS = 3
WINDOW_S = 600.0

OUTCOME = "mic_silent"

# device_id -> monotonic trip times within the window.
_trips: dict[str, deque] = {}


def reset() -> None:
    """Forget every trip (tests)."""
    _trips.clear()


def _recent(device_id: str, now: float) -> deque:
    q = _trips.setdefault(device_id, deque())
    while q and now - q[0] > WINDOW_S:
        q.popleft()
    return q


def stands_down(device) -> str:
    """Why this device's stream is not this watchdog's to judge, or ""."""
    if getattr(device, "private_listening", False):
        return "private listening"     # session audio, closed by the Echo
    if getattr(device, "mic_gated", False):
        return "gated turn stream"     # skips frames in silence by design
    if getattr(device, "muted", False):
        return "muted"                 # the Echo owns mute: zeros or nothing
    if not getattr(device, "wake_word_enabled", True):
        return "wake word off"         # nothing streams while off (#286)
    if getattr(device, "data_ws", None) is None:
        return "data plane down"       # a transport outage, handled elsewhere
    return ""


class TurnWatch:
    """One per listening phase. Feed it frames; ask it on each loop pass."""

    def __init__(self, device_id: str, started_at: float):
        self.device_id = device_id
        self.started_at = started_at
        self.last_frame_at: float | None = None
        self._suspect_at: float | None = None
        # Fired, or rate limited: either way, done judging this turn.
        self.done = False

    def heard(self, now: float) -> None:
        """A frame (audio, not a sentinel) left the turn's queue."""
        self.last_frame_at = now
        self._suspect_at = None

    def gap(self, now: float, data_connected_at: float = 0.0) -> tuple[float, float]:
        """(silence so far, the limit it is judged against)."""
        since = self.started_at if self.last_frame_at is None else self.last_frame_at
        # data_connected_at is stamped with loop.time(), which is
        # time.monotonic() on the default asyncio loop, so it compares here.
        if data_connected_at > since:
            # The link was replaced since the last frame: the new one is
            # judged from when it opened, with its own grace.
            return now - data_connected_at, FRESH_LINK_GRACE_S
        return now - since, SILENT_S

    def _judged_gap(self, now: float, device, queued: int):
        """The gap and its limit, or None when there is nothing to judge."""
        if self.done or queued or stands_down(device):
            # Frames waiting in the queue are not silence.
            return None
        return self.gap(now, getattr(device, "data_connected_at", 0.0) or 0.0)

    def stalled(self, now: float, device, queued: int = 0) -> bool:
        """Frames missing long enough that a no-speech verdict is premature.

        False whenever check() could not fire, so holding no-speech on this
        never holds a turn that nothing else would end.
        """
        judged = self._judged_gap(now, device, queued)
        return judged is not None and judged[0] >= STALL_S

    def check(self, now: float, device, queued: int = 0) -> tuple[bool, str]:
        """(fire, why). Fires at most once per turn, and records the trip.

        `why` without `fire` is the rate limit standing the watchdog down
        for the rest of this turn; the caller logs it once.
        """
        judged = self._judged_gap(now, device, queued)
        if judged is None or judged[0] < judged[1]:
            self._suspect_at = None
            return False, ""
        if self._suspect_at is None:
            self._suspect_at = now
            return False, ""
        if now - self._suspect_at < CONFIRM_S:
            return False, ""
        self.done = True
        recent = _recent(self.device_id, now)
        if len(recent) >= MAX_TRIPS:
            return False, (f"rate limited: {len(recent)} trips in "
                           f"{WINDOW_S / 60:.0f} min")
        recent.append(now)
        what = ("no mic frames at all" if self.last_frame_at is None
                else "no mic frames")
        return True, f"{what} for {judged[0]:.1f}s"

    def trips(self, now: float) -> int:
        """Trips for this device within the window, this one included."""
        return len(_recent(self.device_id, now))
