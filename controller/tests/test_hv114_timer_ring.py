"""HV-114: the kitchen-timer countdown ring survives turns, is blue,
flashes blue when it finishes (after any turn), and cancel clears it.

2026-12-11 12:21 MST: leo_hub painted the countdown on the Kitchen Dot, HA's
announce-then-listen follow-up ended `no_speech`, and the turn-end ring
clear wiped the countdown for good.
"""

import asyncio

import _sources
import em_timerring
import em_timers


class FakeDot:
    def __init__(self):
        self.device_id = "G090LF11747306JA"
        self.led_anim_capable = True
        self.voice_lock = asyncio.Lock()
        self.sent = []

    async def send_led_anim(self, anim):
        self.sent.append(anim)


_starter = None


def setup_function(_):
    # These fakes have no alarm; HV-142's ring is tests/test_hv142_timer_alarm.py.
    global _starter
    _starter = em_timerring._alarm_starter
    em_timerring.set_alarm_starter(None)
    em_timerring.reset()


def teardown_function(_):
    em_timerring.reset()
    em_timerring.set_alarm_starter(_starter)


def test_countdown_is_blue():
    anim = em_timers.countdown_anim(2700, 2700)
    assert em_timers.COUNTDOWN_COLOR == [0, 80, 255]
    assert anim["colors"] == [[0, 80, 255]]
    assert em_timerring.FINISH_COLOR == [0, 80, 255]


def test_restored_after_no_speech_follow_up():
    """What leds_off paints at a turn end while the countdown runs."""
    async def main():
        dot = FakeDot()
        em_timerring.start(dot.device_id, 2700, 2700)
        loop = asyncio.get_running_loop()
        anim = em_timerring.restore_anim(dot.device_id, now=loop.time() + 60)
        return anim
    anim = asyncio.run(main())
    assert anim["pattern"] == "countdown"
    assert anim["totalSec"] == 2700
    # Remaining follows the deadline, never the original duration.
    assert anim["remainingSec"] == 2640
    assert anim["colors"] == [[0, 80, 255]]


def test_durations_are_painted_as_received():
    async def main():
        cd = em_timerring.start("d", 2700, 2700)
        return cd.total, round(cd.deadline - asyncio.get_running_loop().time())
    assert asyncio.run(main()) == (2700, 2700)


def test_turn_end_cue_then_countdown():
    async def main():
        dot = FakeDot()
        em_timerring.start(dot.device_id, 600, 600)
        await em_timerring.restore_after(dot, {"pattern": "pulse", "ttlSec": 0.05})
        return dot.sent
    sent = asyncio.run(main())
    assert len(sent) == 1 and sent[0]["pattern"] == "countdown"


def test_cue_restore_yields_to_a_new_turn():
    async def main():
        dot = FakeDot()
        em_timerring.start(dot.device_id, 600, 600)
        async with dot.voice_lock:
            await em_timerring.restore_after(dot, {"ttlSec": 0.05})
        return dot.sent
    assert asyncio.run(main()) == []


def test_finished_flash_then_nothing_to_restore():
    async def main():
        dot = FakeDot()
        em_timerring.start(dot.device_id, 1, 1)
        em_timerring.arm_finish(dot)
        await asyncio.sleep(1.15)
        return dot.sent, em_timerring.restore_anim(dot.device_id)
    sent, after = asyncio.run(main())
    assert len(sent) == 1
    assert sent[0]["pattern"] == "pulse"
    assert sent[0]["colors"] == [[0, 80, 255]]
    assert sent[0]["periodMs"] <= 250 and sent[0]["ttlSec"] > 0  # fast, self-clearing
    assert after is None


def test_finish_during_a_turn_flashes_right_after_it():
    async def main():
        dot = FakeDot()
        em_timerring.start(dot.device_id, 1, 1)
        await dot.voice_lock.acquire()
        em_timerring.arm_finish(dot)
        await asyncio.sleep(1.3)
        during = list(dot.sent)
        dot.voice_lock.release()
        await asyncio.sleep(em_timerring.FINISH_POLL_S + 0.1)
        return during, dot.sent
    during, sent = asyncio.run(main())
    assert during == []
    assert len(sent) == 1 and sent[0]["colors"] == [[0, 80, 255]]


def test_cancel_clears_and_never_flashes():
    async def main():
        dot = FakeDot()
        em_timerring.start(dot.device_id, 1, 1)
        em_timerring.arm_finish(dot)
        was = em_timerring.cancel(dot.device_id)
        await asyncio.sleep(1.15)
        return was, dot.sent, em_timerring.restore_anim(dot.device_id)
    was, sent, after = asyncio.run(main())
    assert was is True and sent == [] and after is None


def test_ha_timer_does_not_flash():
    async def main():
        dot = FakeDot()
        await em_timerring.paint_ha(dot, 1, 1)
        em_timerring.arm_finish(dot)
        await asyncio.sleep(1.15)
        return dot.sent
    sent = asyncio.run(main())
    assert [a["pattern"] for a in sent] == ["countdown"]


def test_every_ring_clear_goes_back_to_the_countdown():
    """leds_off (turn end, cede, announcement end, reconnect) restores it,
    _leds_turn_end restores after a cue, and the hub endpoint records and
    cancels the countdown."""
    off = _sources.code_only(_sources.def_source("leds_off"))
    assert "em_timerring.restore_anim(" in off
    end = _sources.code_only(_sources.def_source("_leds_turn_end"))
    assert "em_timerring.restore_after(" in end
    route = _sources.code_only(_sources.def_source("_post_internal_led_countdown"))
    assert "em_timerring.start(" in route and "em_timerring.arm_finish(" in route
    assert "em_timerring.cancel(" in route
