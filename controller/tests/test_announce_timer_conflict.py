"""
#373: an announcement and a ringing timer on the same 0x02 plane.

`_standalone_play` streamed straight into a chime already in flight (an
announcement landing mid-burst was inaudible, 2026-08-28). It now enters
`em_announce_yield.announcement_turn` first: the ring starts no burst while an
announcement waits or plays, and a burst already on the plane finishes first
(bounded). The wake-word hold (`timer_alarm_hold_t`) is not touched.

em_controller cannot be imported here, so the behaviour is driven through a
ring loop and an announcement written to the same shape as the real ones, and
the source guards at the bottom hold the real ones to that shape.
"""

import ast
import asyncio

import pytest

import _sources
import em_announce_yield as ay

CHIME_S = 0.12
GAP_S = 0.06
POLL_S = 0.005


class FakeDot:
    def __init__(self, ringing=True):
        self.device_id = "G090LF11747306JA"
        self.speaker_busy = 0
        self.announce_yield = 0
        self.timer_alarm_hold_t = 0.0
        self.timer_alarm_ringing = ringing
        self.cancel_event = asyncio.Event()
        # (label, start, end) per playback, and the deepest overlap seen.
        self.plays = []
        self.max_concurrent = 0

    @property
    def timer_alarm_held(self):
        return self.timer_alarm_hold_t > asyncio.get_running_loop().time()


async def _play(d, label, seconds, fail=False):
    """_run_post_turn_playback's speaker_busy discipline."""
    loop = asyncio.get_running_loop()
    d.speaker_busy += 1
    d.max_concurrent = max(d.max_concurrent, d.speaker_busy)
    start = loop.time()
    try:
        await asyncio.sleep(seconds)
        if fail:
            raise RuntimeError("stream failed")
    finally:
        d.speaker_busy -= 1
        d.plays.append((label, start, loop.time()))


async def _ring(d, stop: asyncio.Event):
    """_ring_timer_alarm's loop: gate, clear + repaint, gate again, burst."""
    while not stop.is_set():
        if not ay.ring_may_write(d):
            await asyncio.sleep(0.01)
            continue
        d.cancel_event.clear()
        await asyncio.sleep(0)          # send_led_anim(TIMER_ANIM)
        if not ay.ring_may_write(d):
            continue
        await _play(d, "chime", CHIME_S)
        await asyncio.sleep(GAP_S)


async def _announce(d, seconds=0.2, fail=False):
    """_standalone_play: yield, then clear, interrupt, mic_stop, play."""
    async with ay.announcement_turn(d, poll_s=POLL_S):
        d.cancel_event.clear()
        await asyncio.sleep(0)          # em_player.interrupt, mic_stop
        await _play(d, "announce", seconds, fail=fail)
        return not d.cancel_event.is_set()


def _announce_window(d):
    return next((s, e) for label, s, e in d.plays if label == "announce")


def _chimes(d):
    return [(s, e) for label, s, e in d.plays if label == "chime"]


async def _until(pred, limit=2.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + limit
    while not pred():
        assert loop.time() < end, "condition never reached"
        await asyncio.sleep(0.002)


def _run_with_ring(scenario):
    async def main():
        d = FakeDot()
        stop = asyncio.Event()
        ring = asyncio.create_task(_ring(d, stop))
        try:
            result = await scenario(d)
            # Let the ring resume after the announcement.
            await asyncio.sleep(CHIME_S + GAP_S + 0.1)
        finally:
            stop.set()
            await ring
        return d, result
    return asyncio.run(main())


def _assert_no_overlap(d):
    assert d.max_concurrent == 1
    a0, a1 = _announce_window(d)
    for s, e in _chimes(d):
        assert e <= a0 or s >= a1, f"chime {s:.3f}-{e:.3f} overlaps announce {a0:.3f}-{a1:.3f}"


def test_mid_burst_waits_for_the_chime_then_plays_in_full_and_the_ring_resumes():
    async def scenario(d):
        await _until(lambda: d.speaker_busy == 1)       # a chime is on the plane
        return await _announce(d)

    d, heard = _run_with_ring(scenario)
    assert heard is True
    _assert_no_overlap(d)
    a0, a1 = _announce_window(d)
    first = _chimes(d)[0]
    assert a0 >= first[1], "announcement started before the burst in flight ended"
    assert a1 - a0 >= 0.2 - 0.01, "announcement cut short"
    assert any(s >= a1 for s, _ in _chimes(d)), "ring did not resume"
    assert d.announce_yield == 0


def test_in_the_gap_it_holds_off_the_next_burst_and_the_ring_resumes():
    async def scenario(d):
        await _until(lambda: len(_chimes(d)) == 1)       # first burst done
        assert d.speaker_busy == 0
        return await _announce(d, seconds=GAP_S * 4)     # spans the next burst

    d, heard = _run_with_ring(scenario)
    assert heard is True
    _assert_no_overlap(d)
    _, a1 = _announce_window(d)
    assert any(s >= a1 for s, _ in _chimes(d)), "ring did not resume"
    assert d.announce_yield == 0


def test_an_announcement_arriving_during_the_repaint_still_wins():
    """The ring has passed its first gate and awaits the LED repaint; an
    announcement entering then must stop the burst at the second gate."""
    async def main():
        d = FakeDot()
        assert ay.ring_may_write(d)                      # first gate passed
        async with ay.announcement_turn(d, poll_s=POLL_S):
            assert not ay.ring_may_write(d)              # second gate refuses
        assert ay.ring_may_write(d)
    asyncio.run(main())


def test_the_announcement_never_touches_a_wake_word_hold():
    async def main():
        d = FakeDot()
        loop = asyncio.get_running_loop()
        d.timer_alarm_hold_t = until = loop.time() + 30.0
        heard = await _announce(d)
        # Still held for the dismissal listen, by the hold and only the hold.
        return d, until, heard, ay.ring_may_write(d)
    d, until, heard, may_write = asyncio.run(main())
    assert heard is True
    assert d.timer_alarm_hold_t == until
    assert d.announce_yield == 0
    assert may_write is False


def test_the_yield_is_released_when_the_announcement_raises():
    async def scenario(d):
        await _until(lambda: d.speaker_busy == 1)
        with pytest.raises(RuntimeError):
            await _announce(d, fail=True)
        assert d.announce_yield == 0
        return None

    d, _ = _run_with_ring(scenario)
    _, a1 = _announce_window(d)
    assert any(s >= a1 for s, _ in _chimes(d)), "ring did not resume after a failure"


def test_the_yield_is_released_when_cancelled_while_waiting():
    async def main():
        d = FakeDot()
        d.speaker_busy = 1                               # a burst that never ends
        task = asyncio.create_task(_announce(d))
        await _until(lambda: d.announce_yield == 1)
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return d
    d = asyncio.run(main())
    assert d.announce_yield == 0
    assert d.plays == []                                 # never wrote the plane


def test_the_wait_is_bounded_when_the_device_never_reports():
    async def main():
        d = FakeDot()
        d.speaker_busy = 1
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        async with ay.announcement_turn(d, timeout_s=0.1, poll_s=POLL_S):
            waited = loop.time() - t0
        return waited
    waited = asyncio.run(main())
    assert 0.1 <= waited < 0.5


def test_the_wait_is_bounded_well_under_the_announcement_cap():
    """HA blocks on the announcement; waiting out a burst must leave nearly
    all of the whole-announcement cap for the fetch and the playback."""
    import em_announce
    assert ay.BURST_WAIT_S * 4 <= em_announce.ANNOUNCE_TIMEOUT_S


def test_with_no_alarm_ringing_nothing_waits():
    """Existing behaviour: an announcement takes the speaker at once."""
    async def main():
        d = FakeDot(ringing=False)
        d.speaker_busy = 1                               # e.g. a voice reply
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        async with ay.announcement_turn(d, timeout_s=5.0, poll_s=POLL_S):
            return loop.time() - t0
    assert asyncio.run(main()) < 0.05


def test_overlapping_announcements_are_counted():
    async def main():
        d = FakeDot()
        async with ay.announcement_turn(d):
            async with ay.announcement_turn(d):
                assert d.announce_yield == 2
            assert d.announce_yield == 1
            assert not ay.ring_may_write(d)
        return d.announce_yield
    assert asyncio.run(main()) == 0


# ── The real code keeps the shape exercised above ────────────────────────────

def test_the_ring_gates_every_burst_twice_on_ring_may_write():
    _, ring = _sources.find_def("_ring_timer_alarm")
    src = ast.unparse(ring)
    assert src.count("em_announce_yield.ring_may_write(device)") == 2
    second = src.rindex("em_announce_yield.ring_may_write(device)")
    led = src.index("send_led_anim(")
    play = src.index("await _run_post_turn_playback(device, pcm)")
    assert led < second < play
    # Nothing is awaited between the last gate and the playback.
    assert "await" not in src[second:play]


def test_standalone_play_yields_before_it_clears_or_plays():
    _, play = _sources.find_def("_standalone_play")
    withs = [n for n in ast.walk(play) if isinstance(n, ast.AsyncWith)]
    assert len(withs) == 1
    w = withs[0]
    assert "em_announce_yield.announcement_turn(_d)" in ast.unparse(w.items[0])
    body = ast.unparse(ast.Module(body=w.body, type_ignores=[]))
    # Everything that touches the plane or cancel_event is inside the yield.
    for call in ("_d.cancel_event.clear()", "em_player.interrupt(",
                 "_d.mic_stop()", "_run_post_turn_playback(", "_d.mic_start()",
                 "em_player.resume_interrupted("):
        assert call in body, call
    assert body.index("_d.cancel_event.clear()") < body.index("_run_post_turn_playback(")
    # And nothing before it.
    before = ast.unparse(play).split("async with", 1)[0]
    assert "cancel_event.clear()" not in before
    assert "_run_post_turn_playback(" not in before


def test_the_yield_is_not_the_wake_word_hold():
    code = _sources.code_only(
        _sources.source(_sources.CONTROLLER / "em_announce_yield.py"))
    assert "timer_alarm_hold_t" not in code
    assert "_hold_alarms" not in code
