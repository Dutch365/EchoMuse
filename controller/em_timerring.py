"""
HV-114: the kitchen-timer countdown ring survives turns.

hv-086 painted the countdown (`em_timers.countdown_anim`) and kept no state,
so the next ring clear wiped it: 2026-12-11 12:21 MST the Kitchen Dot's
countdown went dark when an announce-then-listen follow-up ended
`no_speech` and `_leds_turn_end` cleared the ring.

This module remembers each Dot's running countdown (total and the loop-clock
deadline). `restore_anim` is what a ring clear paints instead of `off` while
a countdown is running; at the deadline the Dot gets a fast blue time's-up
flash that clears itself (its TTL), deferred until any turn on the Dot ends.
HV-142: a hub countdown then rings the real alarm (em_controller's
start_timer_alarm, registered through set_alarm_starter because em_controller
imports this module): 2026-12-11 18:14 MST a 5-minute Leo kitchen timer only
flashed and finished silently. Home Assistant's own timers (flash=False) ring
through its FINISHED event, never here.
Cancel forgets the countdown and clears. Durations are painted exactly as
received; nothing here scales or adds them.
"""

from __future__ import annotations

import asyncio
import logging
import math
from typing import NamedTuple

import em_tasks
import em_timers

log = logging.getLogger("echomuse.timerring")

# Blue, distinct from mute red, link orange, volume cyan and the amber alarm.
FINISH_COLOR = [0, 80, 255]
FINISH_ANIM = {
    "pattern": "pulse",
    "colors": [list(FINISH_COLOR)],
    "periodMs": 200,
    "ttlSec": 4,
}
# A turn running at the deadline delays the flash at most this long.
FINISH_DEFER_MAX_S = 180.0
FINISH_POLL_S = 0.2


class Countdown(NamedTuple):
    total: int
    deadline: float
    # The hub's countdown flashes at the deadline; Home Assistant's timer
    # rings its own alarm (em_timers.TIMER_ANIM), so it does not.
    flash: bool


_countdowns: dict[str, Countdown] = {}
_finish_tasks: dict[str, asyncio.Task] = {}

# async fn(device) that starts the looping alarm chime; None until
# em_controller registers start_timer_alarm (no import: it imports us).
_alarm_starter = None


def set_alarm_starter(fn) -> None:
    """Register the coroutine function that rings a finished hub timer."""
    global _alarm_starter
    _alarm_starter = fn


def _now() -> float:
    return asyncio.get_running_loop().time()


def start(device_id: str, total: int, left: int, *, flash: bool = True,
          now: float | None = None) -> Countdown:
    """Remember a running countdown (start or update)."""
    now = _now() if now is None else now
    total = max(0, int(total or 0))
    left = max(0, int(left or 0))
    if total <= 0:
        total = left
    left = min(left, total)
    cd = Countdown(total, now + left, flash)
    _countdowns[device_id] = cd
    return cd


def cancel(device_id: str) -> bool:
    """Forget the countdown and any pending flash. True if one was running."""
    task = _finish_tasks.pop(device_id, None)
    if task is not None and not task.done():
        task.cancel()
    return _countdowns.pop(device_id, None) is not None


def active(device_id: str, now: float | None = None) -> Countdown | None:
    cd = _countdowns.get(device_id)
    if cd is None:
        return None
    now = _now() if now is None else now
    if cd.deadline <= now:
        return None
    return cd


def restore_anim(device_id: str, now: float | None = None) -> dict | None:
    """The countdown ring to paint now, or None when none is running."""
    now = _now() if now is None else now
    cd = active(device_id, now)
    if cd is None:
        return None
    left = max(1, math.ceil(cd.deadline - now))
    return em_timers.countdown_anim(cd.total, left)


def arm_finish(device) -> None:
    """Schedule the time's-up flash at the deadline (replaces any earlier one)."""
    device_id = device.device_id
    old = _finish_tasks.pop(device_id, None)
    if old is not None and not old.done():
        old.cancel()
    cd = _countdowns.get(device_id)
    if cd is None or not cd.flash:
        return
    _finish_tasks[device_id] = em_tasks.spawn(
        _finish(device, cd), name=f"timerring-finish-{device_id}")


# The hub's "finished" (HA timer.finished) sends a cancel that can beat our
# own deadline by a moment; a cancel this close to the end is the finish.
FINISH_GRACE_S = 5.0


def finish_now(device, now: float | None = None) -> bool:
    """A hub cancel within FINISH_GRACE_S of a ringing countdown's deadline
    finishes it now (flash + alarm) instead of clearing. True if it did."""
    device_id = device.device_id
    cd = _countdowns.get(device_id)
    if cd is None or not cd.flash:
        return False
    now = _now() if now is None else now
    if cd.deadline - now > FINISH_GRACE_S:
        return False
    cd = cd._replace(deadline=now)
    _countdowns[device_id] = cd
    old = _finish_tasks.pop(device_id, None)
    if old is not None and not old.done():
        old.cancel()
    _finish_tasks[device_id] = em_tasks.spawn(
        _finish(device, cd), name=f"timerring-finish-{device_id}")
    return True


def alarm_ringing(device) -> bool:
    task = getattr(device, "timer_alarm_task", None)
    return bool(task is not None and not task.done())


def _turn_running(device) -> bool:
    lock = getattr(device, "voice_lock", None)
    return bool(lock is not None and lock.locked())


async def _finish(device, cd: Countdown) -> None:
    device_id = device.device_id
    try:
        await asyncio.sleep(max(0.0, cd.deadline - _now()))
        # Finishing inside a turn flashes right after it ends.
        waited = 0.0
        while _turn_running(device) and waited < FINISH_DEFER_MAX_S:
            await asyncio.sleep(FINISH_POLL_S)
            waited += FINISH_POLL_S
        if _countdowns.get(device_id) is not cd:
            return
        _countdowns.pop(device_id, None)
        log.info("[%s] timer ring: time's up (total=%ds) — flash, then alarm",
                 device_id, cd.total)
        if getattr(device, "led_anim_capable", False):
            await device.send_led_anim(dict(FINISH_ANIM, colors=[list(FINISH_COLOR)]))
        # Flash first: the alarm's first burst repaints the ring amber
        # (em_timers.TIMER_ANIM) and clears it when dismissed, so the blue
        # flash marks the finish and the amber ring stays while it rings.
        # start_timer_alarm returns at once (the ring is its own task) and
        # no-ops when one is already ringing.
        starter = _alarm_starter
        if cd.flash and starter is not None:
            try:
                await starter(device)
            except Exception:
                log.exception("[%s] timer ring: alarm failed to start", device_id)
    finally:
        if _finish_tasks.get(device_id) is asyncio.current_task():
            _finish_tasks.pop(device_id, None)


async def restore_after(device, cue: dict) -> None:
    """A turn-end cue retires itself on its TTL; put the countdown back then,
    unless a new turn has the ring by now."""
    await asyncio.sleep(float(cue.get("ttlSec") or 1) + 0.1)
    if _turn_running(device):
        return
    countdown = restore_anim(device.device_id)
    if countdown is not None:
        log.info("[%s] timer ring restored after turn-end cue", device.device_id)
        await device.send_led_anim(countdown)


async def paint_ha(device, total: int, left: int) -> None:
    """Home Assistant's timer STARTED/UPDATED. Its own alarm rings at the
    end (em_timers.TIMER_ANIM), so no blue flash is armed."""
    if not device.led_anim_capable:
        return
    start(device.device_id, total, left, flash=False)
    await device.send_led_anim(em_timers.countdown_anim(total, left))


async def clear_ha(device) -> None:
    """Home Assistant's timer CANCELLED while counting down."""
    cancel(device.device_id)
    if not device.led_anim_capable:
        return
    import em_offlinering  # it imports this module
    await em_offlinering.clear_ring(device)


def reset() -> None:
    """Tests: forget everything."""
    for task in _finish_tasks.values():
        if not task.done():
            task.cancel()
    _finish_tasks.clear()
    _countdowns.clear()
