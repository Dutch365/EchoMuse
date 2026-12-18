"""
HV-255: the HA wake cooldown never cuts off another Dot's pipeline.

2026-12-17 10:13 PM MST: Master Bedroom started `hey grok`; Master Bathroom
reached guard_ha_start 0.808 s later for the same phrase. The cooldown plan
named Master Bedroom (no transcript yet) and guard_ha_start called
cancel_turn(abort_ha=True) on it, so the Dot the person was actually talking
to lost its turn. Two people in two rooms saying the same phrase a second
apart lost one turn the same way.

Now the second Dot only waits out what is left of Home Assistant's
per-phrase cooldown, holding its mic frames, and the first is never touched.
A duplicate_wake_up_detected retry counts from the earlier Dot's start, not a
fresh 2.05 s, and gives up (ha_cooldown) when the buffer cannot hold it.

Time is a fake clock: em_arbiter's `time.monotonic` and `asyncio.sleep` are
replaced for these tests only, so nothing here really waits.
"""

import ast
import asyncio
import types

import pytest

import em_arbiter
import em_esphome
import em_multiwake
import em_state
from _sources import CONTROLLER, MODULES, code_only, source, tree

COOLDOWN = 2.05
FRAME = b"\x00" * 320


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.t

    async def sleep(self, delay, *a, **k):
        self.sleeps.append(delay)
        self.t += max(0.0, delay)
        await _REAL_SLEEP(0)


_REAL_SLEEP = asyncio.sleep


class _AsyncioProxy:
    """The real asyncio with sleep on the fake clock."""

    def __init__(self, clock):
        self._clock = clock

    def __getattr__(self, name):
        if name == "sleep":
            return self._clock.sleep
        return getattr(asyncio, name)


class FakeDevice:
    def __init__(self, device_id: str, maxsize: int = 256, queued: int = 0):
        self.device_id = device_id
        self.voice_queue: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        for _ in range(queued):
            self.voice_queue.put_nowait(FRAME)
        self.last_turn_outcome = None


class FakeSatellite:
    """Stands in for a Dot's live HA pipeline; records anything done to it."""

    def __init__(self, name: str):
        self._log_name = name
        self._duplicate_retry = False
        self._duplicate_retried = False
        self.cancelled: list = []
        self.aborted = 0

    def cancel_turn(self, abort_ha=False, reason="cancelled"):
        self.cancelled.append((abort_ha, reason))

    def abort_ha_run(self):
        self.aborted += 1


class _Arb:
    def __init__(self):
        self.marked = 0

    def mark_pipeline_started(self):
        self.marked += 1


def _guard(device, phrase):
    """guard_ha_start with a stub arbiter, for the tests about the cooldown."""
    return em_arbiter.guard_ha_start(device, phrase, _Arb())


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(em_arbiter, "time", types.SimpleNamespace(
        monotonic=c.monotonic, time=lambda: 0.0))
    monkeypatch.setattr(em_arbiter, "asyncio", _AsyncioProxy(c))
    monkeypatch.setenv("EM_HA_WAKE_COOLDOWN", "1")
    monkeypatch.setenv("EM_HA_WAKE_COOLDOWN_S", str(COOLDOWN))
    em_arbiter.ha_cooldown.reset()
    yield c
    em_arbiter.ha_cooldown.reset()


@pytest.fixture
def live(monkeypatch):
    """Every Dot's 'live pipeline', and a trap on the module-level cancels."""
    sats: dict[str, FakeSatellite] = {}
    calls: list = []

    def cancel_voice_turn(device_id, abort_ha=False, reason="cancelled"):
        calls.append(("cancel_voice_turn", device_id, abort_ha, reason))
        if device_id in sats:
            sats[device_id].cancel_turn(abort_ha=abort_ha, reason=reason)

    def abort_ha_run(device_id):
        calls.append(("abort_ha_run", device_id))
        if device_id in sats:
            sats[device_id].abort_ha_run()

    monkeypatch.setattr(em_esphome, "cancel_voice_turn", cancel_voice_turn)
    monkeypatch.setattr(em_esphome, "abort_ha_run", abort_ha_run)
    return types.SimpleNamespace(sats=sats, calls=calls)


def run(coro):
    return asyncio.run(coro)


def _untouched(live, device_id):
    sat = live.sats[device_id]
    assert sat.cancelled == []
    assert sat.aborted == 0
    assert live.calls == []


# ── The 2026-12-17 replay ─────────────────────────────────────────────────────

def test_replay_master_bathroom_waits_and_master_bedroom_keeps_its_turn(clock, live):
    async def main():
        bedroom = FakeDevice("master_bedroom")
        bathroom = FakeDevice("master_bathroom", queued=4)
        live.sats["master_bedroom"] = FakeSatellite("Master Bedroom")
        live.sats["master_bathroom"] = FakeSatellite("Master Bathroom")
        t0 = clock.t
        assert await _guard(bedroom, "hey grok")
        assert clock.sleeps == []
        clock.t = t0 + 0.808
        assert await _guard(bathroom, "hey grok")
        return t0, bathroom

    t0, bathroom = run(main())
    assert clock.sleeps == [pytest.approx(COOLDOWN - 0.808)]
    assert clock.t - t0 == pytest.approx(COOLDOWN)
    assert bathroom.last_turn_outcome is None
    assert bathroom.voice_queue.qsize() == 4, "buffered frames stay queued for the turn"
    _untouched(live, "master_bedroom")
    row = em_arbiter.ha_cooldown._by_phrase["hey grok"]
    assert row["device"] == "master_bathroom"
    assert row["prior"] == pytest.approx(t0)


def test_two_rooms_same_phrase_one_second_apart_both_start(clock, live):
    """Concurrent: A's turn is in flight while B waits; B keeps every frame
    it buffered, including those that arrived during the wait."""
    starts = []

    async def turn(device, delay):
        await _REAL_SLEEP(0)
        clock.t += delay
        ok = await _guard(device, "hey grok")
        starts.append((device.device_id, ok, clock.t))
        return ok

    async def main():
        a, b = FakeDevice("kitchen"), FakeDevice("office", queued=10)
        live.sats["kitchen"] = FakeSatellite("Kitchen")
        live.sats["office"] = FakeSatellite("Office")
        t0 = clock.t
        assert await turn(a, 0.0)
        task = asyncio.create_task(turn(b, 1.0))
        await _REAL_SLEEP(0)
        await _REAL_SLEEP(0)
        b.voice_queue.put_nowait(FRAME)   # arrives during B's wait
        assert await task
        return t0, b

    t0, b = run(main())
    assert [(d, ok) for d, ok, _ in starts] == [("kitchen", True), ("office", True)]
    assert starts[1][2] - t0 == pytest.approx(COOLDOWN)
    assert b.voice_queue.qsize() == 11
    assert b.last_turn_outcome is None
    _untouched(live, "kitchen")
    _untouched(live, "office")


def test_buffer_overflow_in_the_cooldown_wait_drops_b_and_leaves_a(clock, live):
    async def main():
        a = FakeDevice("kitchen")
        # 2.05 s at 80 ms a frame is 26 more frames; 250 already queued of 256.
        b = FakeDevice("office", maxsize=256, queued=250)
        live.sats["kitchen"] = FakeSatellite("Kitchen")
        assert await _guard(a, "hey grok")
        clock.t += 0.1
        ok = await _guard(b, "hey grok")
        return ok, b

    ok, b = run(main())
    assert ok is False
    assert b.last_turn_outcome == "ha_cooldown"
    assert b.voice_queue.qsize() == 250, "queued frames are not discarded"
    assert clock.sleeps == []
    assert em_arbiter.ha_cooldown._by_phrase["hey grok"]["device"] == "kitchen"
    _untouched(live, "kitchen")


# ── duplicate_wake_up_detected retry ─────────────────────────────────────────

class _Turns:
    def __init__(self):
        self.calls = []

    async def __call__(self, **kw):
        self.calls.append(kw)


async def _after(device, sat, phrase, turns):
    await em_arbiter.after_ha_start(
        device, sat, phrase, None, turns, 0, None, None)


def test_duplicate_retry_waits_only_what_is_left_of_the_prior_start(clock, live):
    async def main():
        a, b = FakeDevice("kitchen"), FakeDevice("office")
        live.sats["kitchen"] = FakeSatellite("Kitchen")
        sat_b = live.sats["office"] = FakeSatellite("Office")
        t0 = clock.t
        em_arbiter.ha_cooldown.note_start("hey grok", "kitchen", t0)
        # B started (cooldown off on its side, or HA's clock disagreed) at 0.5 s.
        em_arbiter.ha_cooldown.note_start("hey grok", "office", t0 + 0.5)
        clock.t = t0 + 0.9
        sat_b._duplicate_retry = True
        turns = _Turns()
        await _after(b, sat_b, "hey grok", turns)
        return t0, sat_b, turns

    t0, sat_b, turns = run(main())
    assert clock.sleeps == [pytest.approx(COOLDOWN - 0.9)], "not a fresh 2.05 s"
    assert clock.sleeps[0] < COOLDOWN - 0.5
    assert len(turns.calls) == 1
    assert turns.calls[0]["wake_word_phrase"] == "hey grok"
    assert sat_b._duplicate_retry is False
    _untouched(live, "kitchen")


def test_duplicate_retry_happens_at_most_once(clock, live, monkeypatch):
    """note_pipeline_error arms the retry only once per turn."""
    monkeypatch.setattr(em_arbiter, "nearest_settings", lambda: {
        "ha_wake_cooldown": True, "ha_wake_cooldown_s": COOLDOWN})
    sat = FakeSatellite("Office")
    for name in ("_ha_vad_end", "_tts_event", "_tts_abort"):
        setattr(sat, name, types.SimpleNamespace(set=lambda: None))
    err = {"code": "duplicate_wake_up_detected", "message": "dup"}

    em_arbiter.note_pipeline_error(sat, err)
    assert sat._duplicate_retry is True
    sat._duplicate_retry = False   # consumed by after_ha_start
    em_arbiter.note_pipeline_error(sat, err)
    assert sat._duplicate_retry is False

    async def main():
        em_arbiter.ha_cooldown.note_start("hey grok", "office", clock.t)
        turns = _Turns()
        await _after(FakeDevice("office"), sat, "hey grok", turns)
        return turns

    assert run(main()).calls == []


def test_same_dot_rapid_rewake_falls_back_to_its_own_start(clock):
    t0 = clock.t
    em_arbiter.ha_cooldown.note_start("hey grok", "office", t0)
    em_arbiter.ha_cooldown.note_start("hey grok", "office", t0 + 1.0)
    assert em_arbiter.ha_cooldown._by_phrase["hey grok"]["prior"] is None
    assert em_arbiter.ha_cooldown.on_duplicate("hey grok", t0 + 1.2, COOLDOWN) == \
        pytest.approx(COOLDOWN - 0.2)


def test_stale_prior_start_falls_back_to_the_current_start(clock):
    t0 = clock.t
    em_arbiter.ha_cooldown.note_start("hey grok", "kitchen", t0)
    em_arbiter.ha_cooldown.note_start("hey grok", "office", t0 + 5.0)
    assert em_arbiter.ha_cooldown.on_duplicate("hey grok", t0 + 5.3, COOLDOWN) == \
        pytest.approx(COOLDOWN - 0.3)


def test_duplicate_retry_skipped_when_the_buffer_cannot_hold_it(clock, live):
    async def main():
        b = FakeDevice("office", maxsize=256, queued=250)
        live.sats["kitchen"] = FakeSatellite("Kitchen")
        sat_b = live.sats["office"] = FakeSatellite("Office")
        t0 = clock.t
        em_arbiter.ha_cooldown.note_start("hey grok", "kitchen", t0)
        em_arbiter.ha_cooldown.note_start("hey grok", "office", t0 + 0.1)
        clock.t = t0 + 0.2
        sat_b._duplicate_retry = True
        turns = _Turns()
        await _after(b, sat_b, "hey grok", turns)
        return b, sat_b, turns

    b, sat_b, turns = run(main())
    assert turns.calls == []
    assert clock.sleeps == []
    assert b.last_turn_outcome == "ha_cooldown"
    assert sat_b._duplicate_retry is False
    _untouched(live, "kitchen")


def test_no_duplicate_means_no_retry(clock):
    async def main():
        turns = _Turns()
        sat = FakeSatellite("Office")
        await _after(FakeDevice("office"), sat, "hey grok", turns)
        return turns

    assert run(main()).calls == []
    assert clock.sleeps == []


# ── What never cools what ────────────────────────────────────────────────────

def test_different_phrases_never_cool_each_other(clock, live):
    async def main():
        live.sats["kitchen"] = FakeSatellite("Kitchen")
        assert await _guard(FakeDevice("kitchen"), "hey leo")
        clock.t += 0.3
        assert await _guard(FakeDevice("office"), "hey grok")

    run(main())
    assert clock.sleeps == []
    _untouched(live, "kitchen")


def test_button_turns_never_cool_or_are_cooled(clock, live):
    async def main():
        live.sats["kitchen"] = FakeSatellite("Kitchen")
        assert await _guard(FakeDevice("kitchen"), "")
        assert await _guard(FakeDevice("office"), "")
        assert await _guard(FakeDevice("kitchen"), "hey grok")
        clock.t += 0.2
        assert await _guard(FakeDevice("office"), "")

    run(main())
    assert clock.sleeps == []
    assert "" not in em_arbiter.ha_cooldown._by_phrase
    _untouched(live, "kitchen")


def test_cooldown_disabled_means_no_wait_no_cancel_no_retry(clock, live, monkeypatch):
    monkeypatch.setenv("EM_HA_WAKE_COOLDOWN", "0")

    async def main():
        live.sats["kitchen"] = FakeSatellite("Kitchen")
        sat_b = live.sats["office"] = FakeSatellite("Office")
        assert await _guard(FakeDevice("kitchen"), "hey grok")
        clock.t += 0.2
        b = FakeDevice("office")
        assert await _guard(b, "hey grok")
        sat_b._ha_vad_end = sat_b._tts_event = sat_b._tts_abort = \
            types.SimpleNamespace(set=lambda: None)
        em_arbiter.note_pipeline_error(
            sat_b, {"code": "duplicate_wake_up_detected", "message": "dup"})
        turns = _Turns()
        await _after(b, sat_b, "hey grok", turns)
        return sat_b, turns

    sat_b, turns = run(main())
    assert clock.sleeps == []
    assert sat_b._duplicate_retry is False
    assert turns.calls == []
    assert em_arbiter.ha_cooldown._by_phrase == {}
    _untouched(live, "kitchen")


# ── mark_pipeline_started goes to the arbiter that contested the phrase ──────

def test_personal_phrase_marks_only_its_own_arbiter(clock, monkeypatch):
    house, grok, other = _Arb(), _Arb(), _Arb()
    monkeypatch.setattr(em_state, "wake_arbiter", house)
    monkeypatch.setattr(em_multiwake, "_arbiters", {"hey grok": grok, "hey jarvis": other})

    run(em_arbiter.guard_ha_start(
        FakeDevice("office"), "hey grok", em_multiwake.contested_arbiter("hey grok")))
    assert (house.marked, grok.marked, other.marked) == (0, 1, 0)


def test_house_word_and_button_mark_the_house_arbiter(clock, monkeypatch):
    house, grok = _Arb(), _Arb()
    monkeypatch.setattr(em_state, "wake_arbiter", house)
    monkeypatch.setattr(em_multiwake, "_arbiters", {"hey grok": grok})

    for phrase in ("Hey Leo", ""):
        run(em_arbiter.guard_ha_start(
            FakeDevice("office"), phrase, em_multiwake.contested_arbiter(phrase)))
    assert (house.marked, grok.marked) == (2, 0)


def test_contested_arbiter_never_creates_one(monkeypatch):
    monkeypatch.setattr(em_multiwake, "_arbiters", {})
    assert em_multiwake.contested_arbiter("hey nobody") is em_state.wake_arbiter
    assert em_multiwake._arbiters == {}


# ── Source guards ────────────────────────────────────────────────────────────

FORBIDDEN = {"cancel_turn", "cancel_voice_turn", "abort_ha_run"}


def _called_names(text: str) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name):
                names.add(f.id)
            elif isinstance(f, ast.Attribute):
                names.add(f.attr)
    return names


def test_em_arbiter_never_cancels_or_aborts_a_pipeline():
    code = code_only(source(CONTROLLER / "em_arbiter.py"))
    assert not (_called_names(code) & FORBIDDEN)
    for name in FORBIDDEN:
        assert name not in code, f"em_arbiter.py mentions {name} in code"


def test_guard_ha_start_takes_no_cancel_callback():
    import inspect
    params = list(inspect.signature(em_arbiter.guard_ha_start).parameters)
    assert params == ["device", "phrase", "arbiter"]
    assert em_arbiter.guard_ha_start.__defaults__ is None, \
        "no default: a forgotten arbiter must fail, never mark the house one"
    assert set(em_arbiter.ha_cooldown.plan("p", "d", 0.0, COOLDOWN)) == {"wait_s"}
    assert not hasattr(em_arbiter.HaWakeCooldown, "note_stt")


def test_every_caller_passes_the_contested_arbiter():
    """em_arbiter may not import em_multiwake, so each caller resolves it."""
    calls = [node for path in MODULES for node in ast.walk(tree(path))
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
             and node.func.attr == "guard_ha_start"]
    assert calls, "nothing calls guard_ha_start"
    for call in calls:
        assert len(call.args) == 3 and not call.keywords
        arb = call.args[2]
        assert isinstance(arb, ast.Call) and isinstance(arb.func, ast.Attribute)
        assert arb.func.attr == "contested_arbiter"
