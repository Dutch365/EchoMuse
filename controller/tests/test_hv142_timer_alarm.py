"""HV-142: a Leo hub kitchen timer rings the real alarm when it finishes.

2026-12-11 18:14 MST a 5-minute Leo timer (POST /api/internal/led_countdown
-> em_timerring.start + arm_finish) finished silently: _finish sent only the
4 s blue flash and never started em_controller.start_timer_alarm, which loops
sounds/timer_finished.flac until voice, button or MAX_RING_S stops it.

em_timerring cannot import em_controller (em_controller imports it), so the
starter is injected (set_alarm_starter). Home Assistant's own timers
(paint_ha, flash=False) ring through HA's FINISHED event and never here.
"""

import asyncio
import logging

import pytest

import _oww_stub
import em_timerring

DOT = "G090LF11747306JA"


class FakeDot:
    def __init__(self):
        self.device_id = DOT
        self.led_anim_capable = True
        self.voice_lock = asyncio.Lock()
        self.sent = []

    async def send_led_anim(self, anim):
        self.sent.append(anim)


@pytest.fixture
def rang(monkeypatch):
    calls = []

    async def starter(device):
        calls.append((device, list(device.sent)))

    monkeypatch.setattr(em_timerring, "_alarm_starter", None)
    em_timerring.set_alarm_starter(starter)
    em_timerring.reset()
    yield calls
    em_timerring.reset()


def _hub_timer(dot, seconds=1):
    em_timerring.start(dot.device_id, seconds, seconds)
    em_timerring.arm_finish(dot)


def test_hub_countdown_rings_the_alarm_once_after_the_flash(rang):
    async def main():
        dot = FakeDot()
        _hub_timer(dot)
        await asyncio.sleep(1.2)
        return dot
    dot = asyncio.run(main())
    assert len(rang) == 1
    device, painted_before = rang[0]
    assert device is dot
    # The blue time's-up flash went first; the alarm then paints its own ring.
    assert [a["colors"] for a in painted_before] == [[[0, 80, 255]]]


def test_cancelled_before_the_deadline_never_rings(rang):
    async def main():
        dot = FakeDot()
        _hub_timer(dot)
        em_timerring.cancel(dot.device_id)
        await asyncio.sleep(1.2)
        return dot
    dot = asyncio.run(main())
    assert rang == [] and dot.sent == []


def test_replaced_countdown_rings_only_for_the_new_one(rang):
    async def main():
        dot = FakeDot()
        _hub_timer(dot, 1)
        _hub_timer(dot, 2)  # an update re-arms
        await asyncio.sleep(1.2)
        early = len(rang)
        await asyncio.sleep(1.0)
        return early
    early = asyncio.run(main())
    assert early == 0 and len(rang) == 1


def test_finish_inside_a_turn_rings_when_the_turn_ends(rang):
    async def main():
        dot = FakeDot()
        _hub_timer(dot)
        await dot.voice_lock.acquire()
        await asyncio.sleep(1.3)
        during = len(rang)
        dot.voice_lock.release()
        await asyncio.sleep(em_timerring.FINISH_POLL_S + 0.1)
        return during
    during = asyncio.run(main())
    assert during == 0
    assert len(rang) == 1


def test_ha_countdown_does_not_ring_here(rang):
    async def main():
        dot = FakeDot()
        await em_timerring.paint_ha(dot, 1, 1)
        em_timerring.arm_finish(dot)
        await asyncio.sleep(1.2)
    asyncio.run(main())
    assert rang == []  # HA's FINISHED event rings it; no double ring


def test_a_starter_that_raises_is_logged_not_swallowed(monkeypatch, caplog):
    async def broken(device):
        raise RuntimeError("no speaker")

    monkeypatch.setattr(em_timerring, "_alarm_starter", broken)
    em_timerring.reset()

    async def main():
        dot = FakeDot()
        _hub_timer(dot)
        await asyncio.sleep(1.2)
        return dot, dict(em_timerring._finish_tasks)
    with caplog.at_level(logging.ERROR, logger="echomuse.timerring"):
        dot, pending = asyncio.run(main())
    em_timerring.reset()
    assert len(dot.sent) == 1  # the flash still went
    assert pending == {}  # the finish task ended cleanly
    assert any("alarm failed to start" in r.getMessage() and r.exc_info
               for r in caplog.records)


# ── em_controller wiring ──────────────────────────────────────────────────

@pytest.fixture
def em_controller():
    _oww_stub.install()
    import em_controller as mod
    return mod


def test_em_controller_registers_start_timer_alarm(em_controller):
    assert em_timerring._alarm_starter is em_controller.start_timer_alarm


def test_a_hub_ring_is_dismissed_even_with_no_ha_timer():
    """Button and voice dismissal go through the esphome server's
    dismiss_timer_alarm, which stopped the ring only when HA's timer registry
    held a finished timer. A hub ring has none, so the chime kept going."""
    import em_esphome
    import em_timers

    stops = []

    async def stop():
        stops.append(True)

    server = object.__new__(em_esphome.DeviceESPhomeServer)
    server._timers = em_timers.TimerRegistry()
    server._stop_alarm = stop
    was_ha = asyncio.run(server.dismiss_timer_alarm())
    assert was_ha is False and stops == [True]


def test_stop_timer_alarm_is_harmless_when_nothing_rings(em_controller):
    class Dot:
        timer_alarm_task = None
    assert asyncio.run(em_controller.stop_timer_alarm(Dot())) is False


# The hub's "finished" path sends a cancel when HA's timer ends, which can
# land a moment before the controller's own deadline.
def test_hub_cancel_at_the_deadline_rings_instead_of_clearing(rang):
    async def main():
        dot = FakeDot()
        _hub_timer(dot, seconds=3)
        assert em_timerring.finish_now(dot) is True
        await asyncio.sleep(0.2)
        return dot
    dot = asyncio.run(main())
    assert len(rang) == 1 and rang[0][0] is dot
    assert em_timerring.active(dot.device_id) is None


def test_hub_cancel_well_before_the_deadline_is_a_real_cancel(rang):
    async def main():
        dot = FakeDot()
        _hub_timer(dot, seconds=60)
        did = em_timerring.finish_now(dot)
        em_timerring.cancel(dot.device_id)
        await asyncio.sleep(0.2)
        return did
    assert asyncio.run(main()) is False
    assert rang == []


def test_ha_countdown_cancel_near_the_end_never_rings_here(rang):
    async def main():
        dot = FakeDot()
        em_timerring.start(dot.device_id, 3, 3, flash=False)
        return em_timerring.finish_now(dot)
    assert asyncio.run(main()) is False
    assert rang == []


def test_alarm_ringing_reads_the_device_task():
    async def main():
        dot = FakeDot()
        assert em_timerring.alarm_ringing(dot) is False
        dot.timer_alarm_task = asyncio.ensure_future(asyncio.sleep(1))
        ringing = em_timerring.alarm_ringing(dot)
        dot.timer_alarm_task.cancel()
        return ringing
    assert asyncio.run(main()) is True
