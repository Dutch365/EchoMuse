"""
em_announce_yield.py — an announcement and a ringing timer sharing the 0x02
plane (#373).

`_ring_timer_alarm` asks before every burst whether anything else holds the
speaker (`speaker_busy`, a wake-word hold). `_standalone_play` asked nothing:
it cleared `cancel_event`, interrupted media and streamed straight into a
chime already in flight. Two writers interleave frames on 0x02 and the device
plays whichever it reads; measured 2026-08-28, an announcement that landed
mid-burst was inaudible.

The fix here is the bounded half of the decided model (docs/history/
controller.md, "Timers, and owners are COUNTED not flagged"): the
announcement waits for the BURST in flight, never for the whole ring. HA
blocks on the announce call holding `_is_announcing`, so waiting out a
15-minute MAX_RING_S would fail every later announcement to that satellite;
a chime is 1.68s of every 2.3s, so waiting for one is seconds.

Two pieces, both counted rather than flagged so overlapping announcements
nest and a leak is visible as a number that never returns to zero:

  * `Device.announce_yield` — raised for the life of an announcement. The ring
    tests it with `ring_may_write` before every burst, so no new burst starts
    while the announcement waits or plays, including in the gap between
    bursts. It is NOT `timer_alarm_hold_t`: that deadline belongs to a
    wake-word dismissal listen (`_hold_alarms`), and an announcement that set
    or cleared it would end or extend someone's dismissal.
  * a bounded wait on `speaker_busy`, which is held until the DEVICE reports
    the burst played out of its buffer — the real end of the chime, not the
    end of the socket write.

Split out of em_controller so it can be tested: nothing imports em_controller.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import AsyncIterator

log = logging.getLogger("echomuse.announce")

# The longest an announcement waits for a burst already on the plane before
# playing anyway. A burst is 1.68s of audio plus up to ~1s of device prime, and
# the device reports playback_stats once its channel drains, so a healthy
# device answers in about 3s. Past this the device is not reporting (dropped,
# or wedged), and an announcement that never plays is the worse failure: HA
# is blocked on it. Well under em_announce's whole-announcement cap.
BURST_WAIT_S = 10.0

# How often the wait looks again. Same order as the ring's own 0.1s gate.
POLL_S = 0.05


def ring_may_write(device) -> bool:
    """
    May the timer ring start a burst on the speaker plane right now?

    No while any playback is streaming or draining (`speaker_busy`), while a
    wake word holds the ring silent for a dismissal listen, or while an
    announcement has asked the ring to yield. The ring tests this before each
    burst AND again immediately before streaming, because the LED repaint
    between the two awaits and an announcement can arrive in that window.
    """
    return not (device.speaker_busy
                or device.timer_alarm_held
                or device.announce_yield)


async def wait_for_burst(device, timeout_s: float = BURST_WAIT_S,
                         poll_s: float = POLL_S) -> bool:
    """
    Wait until nothing is streaming or draining on the speaker plane, for at
    most `timeout_s`. Returns whether the plane is clear.

    Polled rather than awaited on an event: `speaker_busy` is a plain counter
    released from `_run_post_turn_playback`'s finally, and the ring gates on
    it the same way.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while device.speaker_busy > 0:
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(poll_s)
    return True


@contextlib.asynccontextmanager
async def announcement_turn(device, timeout_s: float = BURST_WAIT_S,
                            poll_s: float = POLL_S) -> AsyncIterator[None]:
    """
    Hold the timer ring off for the length of an announcement, and, if a ring
    is sounding, let the burst already on the plane finish first.

    The yield is raised unconditionally (a timer can finish while the
    announcement is playing, and its first burst must not start under it),
    but the WAIT happens only while a ring is sounding. With no alarm the
    announcement keeps today's behaviour exactly: it takes the speaker at
    once, as voice turns and announcements always have (em_player.interrupt).

    The caller clears `cancel_event` only AFTER entering this, once the burst
    in flight has finished: clearing it earlier stomps on that burst's own
    cancel signal (a dismissal or a hold landing during the wait).

    Released in a finally so an announcement that raises or is cancelled
    cannot leave the ring silent for the rest of its 15 minutes.
    """
    device.announce_yield += 1
    try:
        if device.timer_alarm_ringing and device.speaker_busy > 0:
            log.info(f"[{device.device_id}] Announcement waiting for the "
                     f"timer chime in flight")
            if not await wait_for_burst(device, timeout_s, poll_s):
                log.warning(
                    f"[{device.device_id}] Speaker still busy after "
                    f"{timeout_s:.0f}s — playing the announcement anyway")
        yield
    finally:
        device.announce_yield -= 1
