"""HV-142: the kitchen-timer countdown's shrinking tip LED blinks for the whole
countdown (add-on option timer_tip_blink, env TIMER_TIP_BLINK).

The Dot renders the countdown and blinks LED lit-1 while remainingSec <=
countdownBlinkThreshold(total, blinkFraction, blinkFloorSec)
(device/internal/server/animator.go). "always" sends blinkFraction 1.0 on
every spec the controller paints, so the threshold is the whole timer; "end"
is 2.27.3-hv114 (0.10, or the hub's own blink_fraction). No firmware change
and no extra sends: one spec per start / update / restore.
"""

import asyncio
import math

import pytest

import em_routes_internal
import em_state
import em_timerring
import em_timers

DOT = "G090LF11747306JA"


class FakeDot:
    def __init__(self):
        self.device_id = DOT
        self.led_anim_capable = True
        self.voice_lock = asyncio.Lock()
        self.sent = []

    async def send_led_anim(self, anim):
        self.sent.append(anim)


class FakeRequest:
    def __init__(self, body):
        self._body = body
        self.remote = "172.30.33.9"
        self.headers = {}

    async def json(self):
        return self._body


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("TIMER_TIP_BLINK", raising=False)
    # The secret / HA-network gate is tests/test_internal_oww_install.py.
    monkeypatch.setattr(em_routes_internal, "_refuse_before_body", lambda _r: None)
    # These fakes have no alarm; the ring is tests/test_hv142_timer_alarm.py.
    monkeypatch.setattr(em_timerring, "_alarm_starter", None)
    em_timerring.reset()
    yield
    em_timerring.reset()


def _hub(dot, monkeypatch, body):
    monkeypatch.setitem(em_state.devices, dot.device_id, dot)
    body = dict(body, device_id=dot.device_id)
    return em_routes_internal._post_internal_led_countdown(FakeRequest(body))


# ── Device mirror ──────────────────────────────────────────────────────────

def _go_threshold(total, fraction, floor):
    """animator.go countdownBlinkThreshold, with resolveCountdownBlink's clamp."""
    fraction = min(1.0, max(0.0, fraction))
    floor = max(0, floor)
    if total <= 0:
        return 0
    th = int(math.ceil(total * fraction))
    th = max(th, floor)
    return min(th, total)


def _go_lit(total, remaining):
    """animator.go countdownLitCount."""
    if total <= 0 or remaining <= 0:
        return 0
    if remaining >= total:
        return 12
    return min(12, max(1, int(round(remaining / total * 12.0))))


@pytest.mark.parametrize("total", [5, 60, 300, 3600])
def test_full_fraction_blinks_the_tip_for_every_remaining_second(total):
    th = _go_threshold(total, em_timers.TIP_BLINK_ALWAYS_FRACTION, 15)
    assert th == total
    assert em_timers.blink_threshold(total, 1.0, 15) == th
    for remaining in range(1, total + 1):
        assert remaining <= th
        # A tip exists to blink, down to the last LED.
        assert _go_lit(total, remaining) >= 1


@pytest.mark.parametrize("total", [60, 300, 3600])
def test_end_fraction_blinks_only_near_the_end(total):
    th = _go_threshold(total, em_timers.COUNTDOWN_BLINK_FRACTION, 15)
    assert th < total
    assert th == max(15, math.ceil(total * 0.10))


# ── The resolver ───────────────────────────────────────────────────────────

def test_default_is_always(monkeypatch):
    assert em_timers.tip_blink_mode() == "always"
    monkeypatch.setenv("TIMER_TIP_BLINK", "nonsense")
    assert em_timers.tip_blink_mode() == "always"
    monkeypatch.setenv("TIMER_TIP_BLINK", " END ")
    assert em_timers.tip_blink_mode() == "end"


def test_always_overrides_any_fraction():
    anim = em_timers.countdown_anim(600, 300, blink_fraction=0.10)
    assert anim["blinkFraction"] == 1.0
    assert anim["blinkFloorSec"] == 15


def test_end_keeps_the_previous_spec(monkeypatch):
    monkeypatch.setenv("TIMER_TIP_BLINK", "end")
    assert em_timers.countdown_anim(600, 300)["blinkFraction"] == 0.10
    anim = em_timers.countdown_anim(600, 300, blink_fraction=0.25, blink_floor_sec=5)
    assert anim["blinkFraction"] == 0.25
    assert anim["blinkFloorSec"] == 5


def test_rest_of_the_spec_is_unchanged():
    anim = em_timers.countdown_anim(2700, 2700)
    assert anim == {
        "pattern": "countdown",
        "colors": [[0, 80, 255]],
        "totalSec": 2700,
        "remainingSec": 2700,
        "blinkFraction": 1.0,
        "blinkFloorSec": 15,
        "ttlSec": 2730,
    }


# ── Hub led_countdown ──────────────────────────────────────────────────────

@pytest.mark.parametrize("action", ["start", "update"])
def test_hub_fraction_is_overridden_in_always(monkeypatch, action):
    dot = FakeDot()

    async def main():
        resp = await _hub(dot, monkeypatch, {
            "action": action, "total_sec": 2700, "remaining_sec": 1800,
            "blink_fraction": 0.10, "blink_floor_sec": 15,
        })
        assert resp.status == 200
        em_timerring.reset()
    asyncio.run(main())
    assert len(dot.sent) == 1
    anim = dot.sent[0]
    assert anim["blinkFraction"] == 1.0
    # Painted exactly as received.
    assert (anim["totalSec"], anim["remainingSec"]) == (2700, 1800)
    assert anim["colors"] == [[0, 80, 255]]


@pytest.mark.parametrize("action", ["start", "update"])
def test_hub_fraction_is_honoured_in_end(monkeypatch, action):
    monkeypatch.setenv("TIMER_TIP_BLINK", "end")
    dot = FakeDot()

    async def main():
        await _hub(dot, monkeypatch, {
            "action": action, "total_sec": 600, "remaining_sec": 600,
            "blink_fraction": 0.10, "blink_floor_sec": 20,
        })
        await _hub(dot, monkeypatch, {
            "action": action, "total_sec": 600, "remaining_sec": 600,
        })
        em_timerring.reset()
    asyncio.run(main())
    assert [(a["blinkFraction"], a["blinkFloorSec"]) for a in dot.sent] == [
        (0.10, 20), (em_timers.COUNTDOWN_BLINK_FRACTION, em_timers.COUNTDOWN_BLINK_FLOOR_SEC)]


def test_hub_cancel_still_clears(monkeypatch):
    dot = FakeDot()

    async def main():
        await _hub(dot, monkeypatch, {"action": "start", "total_sec": 600, "remaining_sec": 600})
        await _hub(dot, monkeypatch, {"action": "cancel"})
        return em_timerring.active(DOT)
    assert asyncio.run(main()) is None
    assert dot.sent[-1] == {"pattern": "off"}
    assert len(dot.sent) == 2


def test_one_send_per_start_then_finish_flash_unchanged(monkeypatch):
    """No per-second loop: the Dot animates locally. The time's-up flash is
    still HV-114's fast blue pulse."""
    dot = FakeDot()

    async def main():
        await _hub(dot, monkeypatch, {"action": "start", "total_sec": 1, "remaining_sec": 1})
        await asyncio.sleep(0.6)
        mid = list(dot.sent)
        await asyncio.sleep(0.8)
        return mid
    mid = asyncio.run(main())
    assert len(mid) == 1 and mid[0]["blinkFraction"] == 1.0
    assert len(dot.sent) == 2
    assert dot.sent[1] == {"pattern": "pulse", "colors": [[0, 80, 255]],
                           "periodMs": 200, "ttlSec": 4}
    assert em_timerring.FINISH_ANIM == dot.sent[1]


# ── Restores and Home Assistant's timer ────────────────────────────────────

@pytest.mark.parametrize("elapsed,left", [
    (0, 720),        # 12 lit
    (360, 360),      # half way
    (700, 20),       # 1 LED remaining
    (719.5, 1),      # last second
])
def test_restore_anim_blinks_the_whole_way(elapsed, left):
    em_timerring.start(DOT, 720, 720, now=1000.0)
    anim = em_timerring.restore_anim(DOT, now=1000.0 + elapsed)
    assert anim["remainingSec"] == left
    assert anim["totalSec"] == 720
    assert anim["blinkFraction"] == 1.0
    th = _go_threshold(anim["totalSec"], anim["blinkFraction"], anim["blinkFloorSec"])
    assert left <= th
    assert _go_lit(720, left) >= 1


def test_restore_anim_end_mode(monkeypatch):
    monkeypatch.setenv("TIMER_TIP_BLINK", "end")
    em_timerring.start(DOT, 720, 720, now=0.0)
    assert em_timerring.restore_anim(DOT, now=360.0)["blinkFraction"] == 0.10


def test_restore_after_turn_end_cue_sends_one_spec():
    dot = FakeDot()

    async def main():
        em_timerring.start(dot.device_id, 600, 600)
        await em_timerring.restore_after(dot, {"pattern": "pulse", "ttlSec": 0.05})
    asyncio.run(main())
    assert len(dot.sent) == 1 and dot.sent[0]["blinkFraction"] == 1.0


@pytest.mark.parametrize("mode,fraction", [(None, 1.0), ("end", 0.10)])
def test_paint_ha(monkeypatch, mode, fraction):
    if mode:
        monkeypatch.setenv("TIMER_TIP_BLINK", mode)
    dot = FakeDot()

    async def main():
        await em_timerring.paint_ha(dot, 300, 240)   # STARTED / UPDATED
        await asyncio.sleep(0.05)
        await em_timerring.clear_ha(dot)              # CANCELLED
    asyncio.run(main())
    assert len(dot.sent) == 2
    assert dot.sent[0]["blinkFraction"] == fraction
    assert (dot.sent[0]["totalSec"], dot.sent[0]["remainingSec"]) == (300, 240)
    assert dot.sent[1] == {"pattern": "off"}


def test_ha_end_alarm_unchanged():
    assert em_timers.TIMER_ANIM == {
        "pattern": "pulse", "colors": [[255, 170, 0]], "periodMs": 500, "ttlSec": 5,
    }
