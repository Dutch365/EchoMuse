"""
The silent-mic watchdog (HV-317, em_micwatch).

A Dot whose capture stops mid-listen (upstream #1396) is deaf while it still
says it is listening, and the #299 wake-stream watchdog stands down for the
whole turn. These pin the policy on its own clock, then drive the real mic
loop and the real turn with a fake Dot whose frames stop.

The false-fire cases are the point: idle, jitter, thinking and playback,
mute, wake word off, a gated or private stream, a data plane that is down
or just replaced, a controller stall, and a watchdog that has tripped too
often.
"""

import asyncio
import types

import numpy as np
import pytest

import _oww_stub

_oww_stub.install()
try:
    import em_esphome
    import em_micwatch
    import em_speechgate
    import em_turnclock
finally:
    _oww_stub.uninstall()

from esphome.vendor import api_pb2  # noqa: E402
from esphome.vendor.api_pb2 import VoiceAssistantEvent as ET  # noqa: E402

DEV = "G090LF0000000001"


@pytest.fixture(autouse=True)
def _fresh():
    em_micwatch.reset()
    yield
    em_micwatch.reset()


def dot(**over):
    """A healthy, listening, ungated, connected Dot as the policy reads it."""
    d = types.SimpleNamespace(
        device_id=DEV, private_listening=False, mic_gated=False, muted=False,
        wake_word_enabled=True, data_ws=object(), data_connected_at=0.0)
    for k, v in over.items():
        setattr(d, k, v)
    return d


def fire_at(w, device, times, queued=0):
    """First time in `times` at which check() fires, or None."""
    for t in times:
        fire, _ = w.check(t, device, queued)
        if fire:
            return t
    return None


def ticks(start, stop, step=1.0):
    t = start
    while t <= stop:
        yield t
        t += step


# ── The policy ──────────────────────────────────────────────────────────────

def test_a_stream_that_stops_mid_listen_fires_after_the_threshold():
    w = em_micwatch.TurnWatch(DEV, 100.0)
    for t in ticks(100.0, 102.0, 0.08):
        w.heard(t)
    at = fire_at(w, dot(), ticks(102.5, 120.0, 0.5))
    assert at is not None
    gap = at - w.last_frame_at
    assert em_micwatch.SILENT_S + em_micwatch.CONFIRM_S <= gap + 1e-9 <= em_micwatch.SILENT_S + 2.0


def test_a_turn_that_never_gets_a_frame_fires_from_listen_start():
    w = em_micwatch.TurnWatch(DEV, 100.0)
    assert fire_at(w, dot(), ticks(100.0, 105.0, 0.5)) is None
    assert fire_at(w, dot(), ticks(105.5, 107.0, 0.5)) is not None


def test_fires_once_per_turn():
    w = em_micwatch.TurnWatch(DEV, 0.0)
    assert fire_at(w, dot(), ticks(0.0, 10.0, 0.5)) is not None
    assert fire_at(w, dot(), ticks(10.0, 30.0, 0.5)) is None


def test_frames_every_80ms_never_fire():
    """Idle room, quiet room: the ungated stream keeps coming."""
    w = em_micwatch.TurnWatch(DEV, 0.0)
    t = 0.0
    while t < 60.0:
        w.heard(t)
        assert w.check(t + 0.04, dot()) == (False, "")
        assert not w.stalled(t + 0.04, dot())
        t += 0.08


@pytest.mark.parametrize("gap", [0.5, 1.2, 2.6, 4.5])
def test_jitter_gaps_under_the_threshold_never_fire(gap):
    """2.6s is the worst RTT excursion measured on this fleet (#139)."""
    w = em_micwatch.TurnWatch(DEV, 0.0)
    w.heard(1.0)
    assert fire_at(w, dot(), ticks(1.0, 1.0 + gap, 0.25)) is None
    w.heard(1.0 + gap)
    assert fire_at(w, dot(), ticks(1.0 + gap, 1.0 + gap + 4.9, 0.25)) is None


def test_one_check_past_the_threshold_is_not_enough():
    """A controller event-loop stall looks like a gap on the first check
    after it; the frames it delayed are queued before the next one."""
    w = em_micwatch.TurnWatch(DEV, 0.0)
    w.heard(1.0)
    assert w.check(7.0, dot()) == (False, "")        # suspect only
    assert w.check(7.0 + em_micwatch.CONFIRM_S / 2, dot()) == (False, "")
    w.heard(7.01)                                     # the backlog lands
    assert w.check(7.6, dot()) == (False, "")


def test_frames_waiting_in_the_queue_are_not_silence():
    w = em_micwatch.TurnWatch(DEV, 0.0)
    w.heard(1.0)
    assert fire_at(w, dot(), ticks(1.0, 20.0, 0.5), queued=3) is None
    assert not w.stalled(10.0, dot(), queued=3)


@pytest.mark.parametrize("over,why", [
    ({"muted": True}, "muted"),
    ({"wake_word_enabled": False}, "wake word off"),
    ({"data_ws": None}, "data plane down"),
    ({"mic_gated": True}, "gated turn stream"),
    ({"private_listening": True}, "private listening"),
])
def test_stands_down(over, why):
    """Muted (the Echo owns mute; zero-filled or no frames), wake word off
    (nothing streams), data plane down (a transport fault, not the mic), a
    VAD-gated turn stream (button, ask_question, private follow-ups: frames
    skip in silence by design) and private-listening sessions (closed by the
    Echo at end of speech)."""
    d = dot(**over)
    assert em_micwatch.stands_down(d) == why
    w = em_micwatch.TurnWatch(DEV, 0.0)
    w.heard(1.0)
    assert fire_at(w, d, ticks(1.0, 60.0, 0.5)) is None
    assert not w.stalled(30.0, d), "a held no-speech must never wait on a watchdog that cannot fire"


def test_a_fake_without_the_attributes_stands_down():
    assert em_micwatch.stands_down(object()) == "data plane down"


def test_a_replaced_data_connection_gets_its_grace():
    """Fresh connection mid-turn: judged from when it opened, with
    FRESH_LINK_GRACE_S rather than SILENT_S."""
    w = em_micwatch.TurnWatch(DEV, 0.0)
    w.heard(1.0)
    d = dot(data_connected_at=4.0)
    grace_end = 4.0 + em_micwatch.FRESH_LINK_GRACE_S
    assert fire_at(w, d, ticks(4.0, grace_end - 0.01, 0.5)) is None
    assert fire_at(w, d, ticks(grace_end, grace_end + 2.0, 0.5)) is not None


def test_a_connection_older_than_the_last_frame_changes_nothing():
    w = em_micwatch.TurnWatch(DEV, 0.0)
    w.heard(10.0)
    assert w.gap(12.0, data_connected_at=5.0) == (2.0, em_micwatch.SILENT_S)


def test_stalled_holds_from_one_second_and_never_when_frames_flow():
    w = em_micwatch.TurnWatch(DEV, 0.0)
    w.heard(1.0)
    assert not w.stalled(1.5, dot())
    assert w.stalled(1.0 + em_micwatch.STALL_S, dot())
    w.heard(2.5)
    assert not w.stalled(2.6, dot())


def test_rate_limit_stands_down_after_max_trips_and_recovers_later():
    def trip(t0):
        w = em_micwatch.TurnWatch(DEV, t0)
        out = []
        for t in ticks(t0, t0 + 10.0, 0.5):
            fire, why = w.check(t, dot())
            if why:
                out.append((fire, why))
        return out, w

    for i in range(em_micwatch.MAX_TRIPS):
        out, _ = trip(i * 20.0)
        assert out and out[0][0], f"trip {i + 1} should fire"
    out, w = trip(100.0)
    assert out == [(False, out[0][1])] and "rate limited" in out[0][1]
    assert not w.stalled(110.0, dot()), "a rate-limited turn must not hold no-speech"
    # Another device is unaffected.
    other = em_micwatch.TurnWatch("OTHER", 100.0)
    assert fire_at(other, dot(device_id="OTHER"), ticks(100.0, 110.0, 0.5)) is not None
    # The window ages out.
    out, _ = trip(em_micwatch.WINDOW_S + 100.0)
    assert out and out[0][0]


def test_trips_counts_the_window():
    w = em_micwatch.TurnWatch(DEV, 0.0)
    fire_at(w, dot(), ticks(0.0, 10.0, 0.5))
    assert w.trips(10.0) == 1
    assert w.trips(10.0 + em_micwatch.WINDOW_S + 1) == 0


# ── The real mic loop ──────────────────────────────────────────────────────

class FakeDot:
    """What _stream_mic_audio and the watchdog read."""

    def __init__(self, **over):
        self.device_id = DEV
        self.voice_queue = asyncio.Queue()
        self.cancel_event = asyncio.Event()
        self.noise_floor = 0.01
        self.private_listening = False
        self.mic_gated = False
        self.muted = False
        self.wake_word_enabled = True
        self.data_ws = object()
        self.data_connected_at = 0.0
        self.turn_history = []
        for k, v in over.items():
            setattr(self, k, v)

    async def beam_lock(self):
        pass


def quiet() -> bytes:
    return np.full(1280, 8, dtype=np.int16).tobytes()


def satellite():
    s = em_esphome.EchoMuseSatellite(
        device_id=DEV, label="Test", mac_address="02:EC:00:00:00:01",
        oww_model_id="hey_jarvis_v0.1", on_disconnected_cb=lambda *_: None,
        oww_model_info=None)
    s._turn_active = True
    return s


@pytest.fixture
def fast(monkeypatch):
    """Shrink the clocks so a test does not wait out real seconds. The
    caller's 1s queue poll stays, so each check is still a real pass."""
    monkeypatch.setattr(em_micwatch, "SILENT_S", 0.4)
    monkeypatch.setattr(em_micwatch, "STALL_S", 0.15)
    monkeypatch.setattr(em_micwatch, "CONFIRM_S", 0.05)
    monkeypatch.setattr(em_speechgate, "new_turn", lambda: None)
    verdict = em_turnclock.no_speech_verdict
    monkeypatch.setattr(em_turnclock, "no_speech_verdict",
                        lambda **kw: verdict(**{**kw, "no_speech_timeout": 0.3,
                                                "first_audio_grace": 0.3}))
    logged = []
    monkeypatch.setattr(em_esphome.em_dbwriter, "submit",
                        lambda fn, *a, **k: logged.append(a))
    return logged


async def _stream(s, dev, frames, budget=5.0):
    for f in frames:
        dev.voice_queue.put_nowait(f)
    await asyncio.wait_for(s._stream_mic_audio(dev, preroll_discard=0), budget)


def test_the_loop_ends_a_deaf_listen_as_mic_silent_not_no_speech(fast):
    s, dev = satellite(), FakeDot()
    asyncio.run(_stream(s, dev, [quiet()] * 3))
    assert s._mic_silent
    assert not s._no_speech_timeout, \
        "no-speech was judged on audio that never arrived"
    assert fast and fast[0][0] == DEV and fast[0][1] == "warn"
    assert "Microphone went silent" in fast[0][3]


def test_a_second_trip_logs_as_an_error(fast):
    for _ in range(2):
        s, dev = satellite(), FakeDot()
        asyncio.run(_stream(s, dev, [quiet()] * 2))
        assert s._mic_silent
    assert [row[1] for row in fast] == ["warn", "error"]


@pytest.mark.parametrize("over", [
    {"muted": True}, {"wake_word_enabled": False}, {"data_ws": None},
    {"mic_gated": True}, {"private_listening": True},
])
def test_the_loop_keeps_the_old_no_speech_exit_where_the_watchdog_stands_down(fast, over):
    s, dev = satellite(), FakeDot(**over)
    asyncio.run(_stream(s, dev, [quiet()] * 3))
    assert s._no_speech_timeout and not s._mic_silent
    assert fast == []


def test_a_quiet_room_with_frames_flowing_is_no_speech(fast):
    """Frames keep coming and nobody speaks: the ordinary no_speech."""
    async def main():
        s, dev = satellite(), FakeDot()

        async def feed():
            while True:
                dev.voice_queue.put_nowait(quiet())
                await asyncio.sleep(0.08)

        feeder = asyncio.ensure_future(feed())
        try:
            await asyncio.wait_for(s._stream_mic_audio(dev, preroll_discard=0), 5)
        finally:
            feeder.cancel()
        return s

    s = asyncio.run(main())
    assert s._no_speech_timeout and not s._mic_silent
    assert fast == []


def test_a_jitter_gap_holds_no_speech_then_lets_it_decide(fast):
    """Frames stop for less than SILENT_S and resume: no-speech is held
    while they are missing, then ends the turn on the audio that came."""
    async def main():
        s, dev = satellite(), FakeDot()

        async def feed():
            dev.voice_queue.put_nowait(quiet())
            await asyncio.sleep(0.3)                       # a stall
            while True:
                dev.voice_queue.put_nowait(quiet())
                await asyncio.sleep(0.08)

        feeder = asyncio.ensure_future(feed())
        try:
            await asyncio.wait_for(s._stream_mic_audio(dev, preroll_discard=0), 5)
        finally:
            feeder.cancel()
        return s

    s = asyncio.run(main())
    assert s._no_speech_timeout and not s._mic_silent


def test_a_vad_sentinel_ends_the_stream_before_any_judgement(fast):
    s, dev = satellite(), FakeDot()
    asyncio.run(_stream(s, dev, [quiet(), em_esphome.VAD_SENTINEL_END]))
    assert not s._mic_silent and not s._no_speech_timeout
    assert fast == []


# ── The whole turn ─────────────────────────────────────────────────────────

class Transport:
    def is_closing(self):
        return False


def test_a_deaf_turn_ends_mic_silent_aborts_ha_and_does_not_wait_for_a_reply(fast, monkeypatch):
    async def no_persist(*_a, **_k):
        pass
    monkeypatch.setattr(em_esphome, "_persist_turn", no_persist)

    async def main():
        s, dev = satellite(), FakeDot()
        s._transport = Transport()
        sent = []
        s._send_one = sent.append
        dev.voice_queue.put_nowait(quiet())
        trace = em_esphome.TurnTrace(trigger="wakeword(0.900)")

        async def ha():
            await asyncio.sleep(0.05)
            s._handle_voice_event(api_pb2.VoiceAssistantEventResponse(
                event_type=ET.VOICE_ASSISTANT_RUN_START))
            s._handle_voice_event(api_pb2.VoiceAssistantEventResponse(
                event_type=ET.VOICE_ASSISTANT_STT_START))

        async def nothing(*_a):
            raise AssertionError("nothing should play")

        helper = asyncio.ensure_future(ha())
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        await asyncio.wait_for(
            s.run_esphome_voice_turn(dev, on_thinking=nothing, post_turn_play=nothing,
                                     trace=trace, preroll_discard=0), 5)
        await helper
        return s, dev, sent, trace, loop.time() - t0

    s, dev, sent, trace, took = asyncio.run(main())
    assert trace.outcome == em_micwatch.OUTCOME
    assert dev.turn_history[-1]["outcome"] == "mic_silent", "not recorded for the Activity tab"
    assert took < 4.0, "the turn waited on a reply HA was never going to send"
    aborts = [m for m in sent if isinstance(m, api_pb2.VoiceAssistantRequest) and not m.start]
    assert len(aborts) == 1, "HA's run must be aborted, never left hanging"
    assert not any(isinstance(m, api_pb2.VoiceAssistantAudio) and m.end for m in sent), \
        "end=True would hand HA a truncated command to act on"
    assert any(isinstance(m, api_pb2.VoiceAssistantAnnounceFinished) for m in sent), \
        "HA's satellite must be told the turn is over"
    assert not s._turn_active


def test_the_flag_resets_per_turn(fast, monkeypatch):
    """A deaf turn's flag left set must not end the next, healthy turn as
    mic_silent (and skip its reply wait)."""
    async def no_persist(*_a, **_k):
        pass
    monkeypatch.setattr(em_esphome, "_persist_turn", no_persist)

    async def main():
        s, dev = satellite(), FakeDot()
        s._turn_active = False
        s._mic_silent = True                       # left by a previous turn
        s._transport = Transport()
        s._send_one = lambda _m: None
        trace = em_esphome.TurnTrace(trigger="wakeword(0.900)")

        async def feed():
            while True:
                dev.voice_queue.put_nowait(quiet())
                await asyncio.sleep(0.08)

        async def ha():
            await asyncio.sleep(0.05)
            for et in (ET.VOICE_ASSISTANT_RUN_START, ET.VOICE_ASSISTANT_STT_START,
                       ET.VOICE_ASSISTANT_STT_END, ET.VOICE_ASSISTANT_INTENT_START,
                       ET.VOICE_ASSISTANT_INTENT_END, ET.VOICE_ASSISTANT_RUN_END):
                s._handle_voice_event(api_pb2.VoiceAssistantEventResponse(event_type=et))

        async def thinking():
            pass

        async def nothing(*_a):
            raise AssertionError("nothing should play")

        feeder, helper = asyncio.ensure_future(feed()), asyncio.ensure_future(ha())
        try:
            await asyncio.wait_for(
                s.run_esphome_voice_turn(dev, on_thinking=thinking,
                                         post_turn_play=nothing, trace=trace,
                                         preroll_discard=0), 5)
            await helper
        finally:
            feeder.cancel()
        return s, trace

    s, trace = asyncio.run(main())
    assert not s._mic_silent
    assert trace.outcome == "silent_reply"


def test_the_outcome_is_a_failure_with_an_led_cue_and_no_tone():
    """Surfaced through what exists: Activity outcome, the diagnose rules,
    the error ring cue. No speaker tone (em_noreply has none for it)."""
    import em_diagnose
    import em_noreply
    assert "mic_silent" in em_diagnose.FAILED_OUTCOMES
    assert em_noreply.reason_code("mic_silent") == "mic_silent"
    assert em_noreply.cue_kind("mic_silent", {"wake_score": 0.99}) == ""
    from pathlib import Path
    src = Path(em_esphome.__file__).with_name("em_controller.py").read_text()
    block = src[src.index("_OUTCOME_ANIM = {"):]
    assert '"mic_silent":    "error_anim"' in block[:block.index("}")]


def test_only_the_listening_loop_asks_the_watchdog():
    """Thinking, TTS, playback, announcements and idle never run
    _stream_mic_audio, so they can never trip it."""
    import _sources
    users = [m.stem for m in _sources.MODULES
             if "TurnWatch(" in _sources.code_only(_sources.source(m))
             and m.stem != "em_micwatch"]
    assert users == ["em_esphome"]
    body = _sources.code_only(_sources.def_source("em_esphome._stream_mic_audio"))
    assert "em_micwatch.TurnWatch(" in body
