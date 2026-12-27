"""
HV-366: the orange ring that says the assistant's upstream (xAI, DNS) is down.

Leo hub posts {"state": "offline"} to /api/internal/led_ring and repeats it
every 60s while the outage lasts, then posts "normal". Everything about the
ring is here: the state and its dead-man deadline, the spec, and the rule for
when a Dot may be painted.

The ring is a RESTING ring, the lowest claim there is. It never paints over,
and never clears, a turn, an announcement, a timer countdown or an alarm. Two
things decide that:

  * the Device's own state (`_phase`, `_turn`), and
  * the last spec sent to that Dot (`note`, called by Device.send_led_anim).
    Several paths light a ring with no flag set: the listening ring before
    arbitration, turn-end cues, the dismissal tail after an alarm. A foreign
    spec owns the ring until it is replaced or its ttlSec runs out.

`leds_off` asks `restore_anim` for the ring to go back to, after the timer
countdown. What no clear covers (a cue retiring itself on the Dot, an unmute,
a Dot that was busy when the hub called) is picked up by `_run`, which also
holds the deadline: a hub that dies cannot leave the fleet orange.

SOLID, for two reasons. The firmware's orange PULSE already means "no
controller", and a pulse restarts its phase on every repaint where a solid
frame does not, so the 60s refresh is invisible.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time

import em_scenes
import em_state
import em_tasks
import em_timerring

log = logging.getLogger("echomuse.offlinering")

DEFAULT_TTL_S = 180
MIN_TTL_S = 5
MAX_TTL_S = 3600

# The link-down orange at the brightest its own pulse reaches (pulseOrange's
# maxBr in device/cmd/server.go), since this one stays lit for a whole outage.
OFFLINE_COLOR = [int(c * 0.6) for c in em_scenes.LINK_ORANGE]
# The Dot's own dead-man outlasts ours, so the controller normally clears.
DEVICE_TTL_MARGIN_S = 5
SWEEP_S = 1.0

OFF_ANIM = {"pattern": "off"}

_deadline: float | None = None
_task: asyncio.Task | None = None


def _now() -> float:
    return time.monotonic()


def is_active() -> bool:
    return _deadline is not None and _deadline > _now()


def clamp_ttl(value) -> int | None:
    """`ttl_sec` as whole seconds within bounds, or None when it is not a
    positive number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value <= 0:
        return None
    return int(min(MAX_TTL_S, max(MIN_TTL_S, value)))


# ── What the Dot is showing ──────────────────────────────────────────────────

def _is_orange(anim: dict | None) -> bool:
    return bool(anim and anim.get("pattern") == "solid"
                and anim.get("colors") == [OFFLINE_COLOR])


def note(device, anim: dict) -> None:
    """Every led_anim spec sent to a Dot passes through here."""
    device.ring_spec = (anim, _now())


def _shows_orange(device) -> bool:
    spec = getattr(device, "ring_spec", None)
    return spec is not None and _is_orange(spec[0])


def _ring_in_use(device) -> bool:
    """The last spec sent is somebody else's and has not expired."""
    spec = getattr(device, "ring_spec", None)
    if spec is None:
        return False
    anim, sent = spec
    if anim.get("pattern") == "off" or _is_orange(anim):
        return False
    ttl = anim.get("ttlSec") or 0
    return ttl <= 0 or _now() < sent + ttl


# ── Who else has a claim ─────────────────────────────────────────────────────

def _phase(device) -> bool:
    """Listening, thinking, speaking, a barge, a countdown or an alarm. All of
    these are over by the time a turn clears its ring."""
    return bool(
        getattr(device, "listening", False)
        or getattr(device, "thinking", False)
        or getattr(device, "speaking", False)
        or getattr(device, "speaker_busy", 0)
        or getattr(device, "barge_detected", False)
        or em_timerring.active(device.device_id) is not None
        or em_timerring.alarm_ringing(device))


def _turn(device) -> bool:
    """A turn or announcement holds the Dot, including between its phases and
    before it has the lock. Still true while a turn clears its own ring."""
    lock = getattr(device, "voice_lock", None)
    paused = getattr(device, "oww_paused", None)
    private = getattr(device, "private_turn_task", None)
    return bool(
        (lock is not None and lock.locked())
        or (paused is not None and paused.is_set())
        or (private is not None and not private.done())
        or getattr(device, "announce_yield", 0))


def busy(device) -> bool:
    return _phase(device) or _turn(device) or _ring_in_use(device)


# ── Painting ─────────────────────────────────────────────────────────────────

def anim() -> dict:
    left = max(0.0, (_deadline or 0.0) - _now())
    return {
        "pattern": "solid",
        "colors": [list(OFFLINE_COLOR)],
        "ttlSec": math.ceil(left) + DEVICE_TTL_MARGIN_S,
    }


def restore_anim(device) -> dict | None:
    """The ring a clear goes back to, or None for dark. For callers that own
    the ring and are giving it up (leds_off)."""
    if (not is_active() or not device.led_anim_capable
            or getattr(device, "muted", False) or _phase(device)):
        return None
    return anim()


async def clear_ring(device) -> None:
    """Clear after a timer is cancelled, from outside any turn: back to orange
    only when no turn is running."""
    resting = None if _turn(device) else restore_anim(device)
    await device.send_led_anim(resting or _off())


def _capable() -> list:
    return [d for d in list(em_state.devices.values()) if d.led_anim_capable]


async def _send(wanted, make) -> tuple[int, int]:
    """Send make() to every capable Dot `wanted` accepts: (sent, not sent).
    `wanted` is asked in the same step as the send, so a turn that starts
    meanwhile is seen. One slow or broken Dot does not hold up the others."""
    async def one(device) -> bool:
        if not wanted(device):
            return False
        await device.send_led_anim(make())
        return True

    results = await asyncio.gather(*(one(d) for d in _capable()),
                                   return_exceptions=True)
    for result in results:
        if isinstance(result, Exception):
            log.warning("offline ring send failed: %r", result)
    return sum(r is True for r in results), sum(r is False for r in results)


def _may_paint(device) -> bool:
    # A muted Dot keeps its own red ring; _run paints it once it is unmuted.
    return restore_anim(device) is not None and not busy(device)


def _may_clear(device) -> bool:
    # Muted Dots too: the firmware keeps the red ring up and only records this,
    # and without it an orange from before the mute returns on unmute.
    return not is_active() and not busy(device)


def _off() -> dict:
    return dict(OFF_ANIM)


async def set_offline(ttl_s: int) -> dict:
    """Start or refresh the outage."""
    global _deadline, _task
    if not is_active():
        log.info("offline ring on (ttl=%ds)", ttl_s)
    _deadline = _now() + ttl_s
    if _task is None or _task.done():
        _task = em_tasks.spawn(_run(), name="offlinering")
    painted, skipped = await _send(_may_paint, anim)
    return {"painted": painted, "skipped_busy": skipped}


async def set_normal(why: str = "normal") -> dict:
    """End the outage. A Dot that is busy clears its own ring when it is done."""
    global _deadline
    if _deadline is not None:
        log.info("offline ring off (%s)", why)
    _deadline = None
    cleared, skipped = await _send(_may_clear, _off)
    return {"painted": 0, "cleared": cleared, "skipped_busy": skipped}


async def _sweep() -> bool:
    """Bring idle Dots to the ring they should show. False when nothing is
    left to watch."""
    if is_active():
        await _send(lambda d: not _shows_orange(d) and _may_paint(d), anim)
    else:
        await _send(lambda d: _shows_orange(d) and _may_clear(d), _off)
    # Read after the send: the hub may have called meanwhile.
    return _deadline is not None or any(_shows_orange(d) for d in _capable())


async def _run() -> None:
    """The dead-man. A refresh only moves `_deadline`."""
    while True:
        left = SWEEP_S if _deadline is None else _deadline - _now()
        await asyncio.sleep(min(SWEEP_S, max(0.0, left)))
        if _deadline is not None and _deadline <= _now():
            await set_normal("ttl expired")
        if not await _sweep():
            return


def reset() -> None:
    """Tests: forget everything."""
    global _deadline, _task
    if _task is not None and not _task.done():
        _task.cancel()
    _deadline = _task = None
