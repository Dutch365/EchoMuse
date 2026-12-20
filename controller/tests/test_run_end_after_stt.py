"""
A RUN_END after STT_START and before INTENT_END ends the turn (#506, #1390).

Home Assistant opens ask_question, announce and start_conversation with
`_cancel_running_pipeline()`. When the turn's own intent is what asked, the
run it cancels is that turn's: RUN_END arrives after STT and before the intent
finished, and the question follows 2ms later. The handler read that RUN_END
as premature and ignored it, so the turn held the voice lock for the 30s
reply wait while the question's listening turn queued behind it.

Measured on a dev Echo, 2026-10-12. Main: wake turn `timeout` at 33.1s,
listening turn `no_speech`, no answer reached the script. With this: wake
turn `superseded` at 3.3s, listening 2ms after the question, `answered`.

These drive the real event handler with the messages HA sends.

An announcement also cancels the run during STT, before STT_END (upstream
wilbowes/EchoMuse#1390, ported in HV-317). That RUN_END must release both the
mic stream and the TTS waiter; the known premature RUN_END before STT_START
must still be ignored.
"""

import asyncio

import _oww_stub

_oww_stub.install()
try:
    import em_esphome
finally:
    _oww_stub.uninstall()

from esphome.vendor import api_pb2  # noqa: E402
from esphome.vendor.api_pb2 import VoiceAssistantEvent as ET  # noqa: E402


def satellite() -> "em_esphome.EchoMuseSatellite":
    s = em_esphome.EchoMuseSatellite(
        device_id="G090LF0000000001", label="Test", mac_address="02:EC:00:00:00:01",
        oww_model_id="hey_jarvis_v0.1", on_disconnected_cb=lambda *_: None,
        oww_model_info=None)
    s._turn_active = True
    return s


def send(s, event_type, **data) -> None:
    msg = api_pb2.VoiceAssistantEventResponse(event_type=event_type)
    for name, value in data.items():
        msg.data.add(name=name, value=value)
    s._handle_voice_event(msg)


def up_to_stt_end(s) -> None:
    send(s, ET.VOICE_ASSISTANT_RUN_START)
    send(s, ET.VOICE_ASSISTANT_STT_START)
    send(s, ET.VOICE_ASSISTANT_STT_END, text="run the question test")


def test_a_run_ended_after_stt_and_before_the_intent_ends_the_turn():
    s = satellite()
    up_to_stt_end(s)
    send(s, ET.VOICE_ASSISTANT_INTENT_START)
    assert not s._tts_event.is_set()
    send(s, ET.VOICE_ASSISTANT_RUN_END)
    assert s._tts_event.is_set(), "the turn would wait out the reply timeout"
    assert s._run_finished, "teardown would abort a run HA already ended"
    assert s._ha_ended_early


def test_it_does_not_need_intent_start():
    s = satellite()
    up_to_stt_end(s)
    send(s, ET.VOICE_ASSISTANT_RUN_END)
    assert s._tts_event.is_set() and s._ha_ended_early


def test_a_run_end_before_stt_is_still_premature():
    """The RUN_END the guard was written for arrives before STT_START, with
    the real one following after TTS_END. It must stay non-terminal."""
    s = satellite()
    send(s, ET.VOICE_ASSISTANT_RUN_START)
    send(s, ET.VOICE_ASSISTANT_RUN_END)
    assert not s._tts_event.is_set()
    assert not s._run_finished and not s._ha_ended_early
    assert not s._ha_vad_end.is_set(), "the mic would stop on a premature RUN_END"


def test_an_announcement_cancelling_during_stt_ends_the_turn():
    s = satellite()
    send(s, ET.VOICE_ASSISTANT_RUN_START)
    send(s, ET.VOICE_ASSISTANT_STT_START)
    assert not s._stt_ended
    send(s, ET.VOICE_ASSISTANT_RUN_END)
    assert s._run_finished and s._ha_ended_early
    assert s._ha_vad_end.is_set(), "mic streaming would continue after HA stopped"
    assert s._tts_event.is_set(), "turn would wait 30 seconds for a TTS reply"
    # Unconditional, so _stream_mic_audio's HA-VAD-end hold (which defers
    # while our gate still hears speech) cannot keep a cancelled run fed.
    assert s._ha_audio_closed


def test_the_premature_run_end_then_the_real_cancel_still_ends_the_turn():
    """The two in one turn: the stray one ignored, the post-STT_START one acted on."""
    s = satellite()
    send(s, ET.VOICE_ASSISTANT_RUN_START)
    send(s, ET.VOICE_ASSISTANT_RUN_END)
    assert not s._ha_ended_early
    send(s, ET.VOICE_ASSISTANT_STT_START)
    send(s, ET.VOICE_ASSISTANT_RUN_END)
    assert s._ha_ended_early and s._tts_event.is_set()


def test_the_cancel_stops_a_stream_whose_speaker_is_still_talking():
    """Drives the real mic loop: frames keep arriving (the user mid-sentence)
    and nothing else would end the stream, yet the cancel must."""
    class Dev:
        def __init__(self):
            self.voice_queue = asyncio.Queue()
            self.cancel_event = asyncio.Event()
            self.noise_floor = 0.01

        async def beam_lock(self):
            pass

    async def main():
        s = satellite()
        dev = Dev()
        s._transport = None
        send(s, ET.VOICE_ASSISTANT_RUN_START)
        send(s, ET.VOICE_ASSISTANT_STT_START)
        send(s, ET.VOICE_ASSISTANT_STT_VAD_START)

        async def feed():
            loud = b"\x00\x40" * 1280
            for i in range(200):
                dev.voice_queue.put_nowait(loud)
                if i == 3:
                    send(s, ET.VOICE_ASSISTANT_RUN_END)
                await asyncio.sleep(0.01)

        feeder = asyncio.ensure_future(feed())
        try:
            await asyncio.wait_for(s._stream_mic_audio(dev, preroll_discard=0), 1.5)
        finally:
            feeder.cancel()
        return s

    s = asyncio.run(main())
    assert s._ha_ended_early


def test_an_stt_error_then_run_end_is_not_superseded():
    """HA's own STT failure is STT_START, ERROR, RUN_END. That RUN_END is
    the failed run closing, not a cancel: it must not read as superseded."""
    s = satellite()
    send(s, ET.VOICE_ASSISTANT_RUN_START)
    send(s, ET.VOICE_ASSISTANT_STT_START)
    send(s, ET.VOICE_ASSISTANT_ERROR, code="stt-no-text-recognized",
         message="No text recognized")
    assert s._tts_event.is_set(), "the ERROR alone must release the reply wait"
    send(s, ET.VOICE_ASSISTANT_RUN_END)
    assert not s._ha_ended_early


# ── The whole turn ─────────────────────────────────────────────────────────

class FakeDot:
    def __init__(self):
        self.device_id = "G090LF0000000001"
        self.voice_queue = asyncio.Queue()
        self.cancel_event = asyncio.Event()
        self.noise_floor = 0.01
        self.turn_history = []

    async def beam_lock(self):
        pass


class Transport:
    def is_closing(self):
        return False


def run_turn(monkeypatch, ha_script, before=None):
    """Drive run_esphome_voice_turn end to end. `ha_script(s)` is a coroutine
    playing HA's events; `before(s)` may leave state from a 'previous turn'."""
    async def no_persist(*_a, **_k):
        pass
    monkeypatch.setattr(em_esphome, "_persist_turn", no_persist)
    monkeypatch.setattr(em_esphome.em_speechgate, "new_turn", lambda: None)

    async def main():
        s, dev = satellite(), FakeDot()
        s._turn_active = False
        s._transport = Transport()
        sent = []
        s._send_one = sent.append
        if before:
            before(s)
        dev.voice_queue.put_nowait(b"\x08\x00" * 1280)
        trace = em_esphome.TurnTrace(trigger="wakeword(0.900)")

        async def nothing(*_a):
            raise AssertionError("nothing should play")

        async def thinking():
            pass

        helper = asyncio.ensure_future(ha_script(s))
        await asyncio.wait_for(
            s.run_esphome_voice_turn(dev, on_thinking=thinking,
                                     post_turn_play=nothing, trace=trace,
                                     preroll_discard=0), 5)
        await helper
        return s, sent, trace

    return asyncio.run(main())


def test_an_stt_error_turn_ends_no_tts_and_tells_ha_it_is_over(monkeypatch):
    """As on 1a80ea6: no_tts, and AnnounceFinished closes HA's satellite."""
    async def ha(s):
        await asyncio.sleep(0.05)
        send(s, ET.VOICE_ASSISTANT_RUN_START)
        send(s, ET.VOICE_ASSISTANT_STT_START)
        await asyncio.sleep(0.05)
        send(s, ET.VOICE_ASSISTANT_ERROR, code="stt-no-text-recognized",
             message="No text recognized")
        send(s, ET.VOICE_ASSISTANT_RUN_END)

    s, sent, trace = run_turn(monkeypatch, ha)
    assert not s._ha_ended_early
    assert trace.outcome == "no_tts"
    assert any(isinstance(m, api_pb2.VoiceAssistantAnnounceFinished) for m in sent), \
        "HA's satellite would stay in Responding"


def test_a_cancel_during_stt_ends_the_whole_turn_superseded(monkeypatch):
    async def ha(s):
        await asyncio.sleep(0.05)
        send(s, ET.VOICE_ASSISTANT_RUN_START)
        send(s, ET.VOICE_ASSISTANT_STT_START)
        await asyncio.sleep(0.05)
        send(s, ET.VOICE_ASSISTANT_RUN_END)

    s, sent, trace = run_turn(monkeypatch, ha)
    assert trace.outcome == "superseded"
    assert not any(isinstance(m, api_pb2.VoiceAssistantAnnounceFinished) for m in sent), \
        "HA would take it as the reply to the announcement it cancelled us for"


def test_a_stt_start_from_a_previous_turn_does_not_carry_over(monkeypatch):
    """A previous turn left STT_START (and the early-end mark) behind; this
    turn's premature RUN_END, before its own STT_START, must still be ignored."""
    seen = {}

    def stale(s):
        s._stt_started = True
        s._ha_ended_early = True

    async def ha(s):
        await asyncio.sleep(0.05)
        send(s, ET.VOICE_ASSISTANT_RUN_START)
        send(s, ET.VOICE_ASSISTANT_RUN_END)          # the premature one
        seen["early"] = s._ha_ended_early
        seen["released"] = s._tts_event.is_set()
        send(s, ET.VOICE_ASSISTANT_STT_START)
        send(s, ET.VOICE_ASSISTANT_STT_VAD_END)
        send(s, ET.VOICE_ASSISTANT_STT_END, text="turn on the light")
        send(s, ET.VOICE_ASSISTANT_INTENT_START)
        send(s, ET.VOICE_ASSISTANT_INTENT_END)
        send(s, ET.VOICE_ASSISTANT_RUN_END)

    s, sent, trace = run_turn(monkeypatch, ha, before=stale)
    assert seen == {"early": False, "released": False}
    assert trace.outcome == "silent_reply"
    assert any(isinstance(m, api_pb2.VoiceAssistantAnnounceFinished) for m in sent)


def test_an_ordinary_turn_is_not_marked():
    s = satellite()
    up_to_stt_end(s)
    send(s, ET.VOICE_ASSISTANT_INTENT_START)
    send(s, ET.VOICE_ASSISTANT_INTENT_END)
    send(s, ET.VOICE_ASSISTANT_RUN_END)
    assert s._run_finished and s._tts_event.is_set()
    assert not s._ha_ended_early


def test_a_run_ha_never_started_is_still_refused_not_superseded():
    s = satellite()
    send(s, ET.VOICE_ASSISTANT_RUN_END)
    assert s._ha_never_started and not s._ha_ended_early


def test_the_turn_records_it_and_does_not_answer_an_announcement_it_did_not_play():
    """Source shape for the two things the turn body does with the flag: its
    own outcome, and no AnnounceFinished, which HA would take as the reply to
    the question it has just sent."""
    from pathlib import Path
    src = Path(em_esphome.__file__).read_text()
    assert 'elif self._ha_ended_early:' in src
    assert 'trace.outcome = "superseded"' in src
    guard = src.index("if not self._ha_ended_early:")
    sent = src.index("VoiceAssistantAnnounceFinished(success=True)", guard)
    assert sent - guard < 120
