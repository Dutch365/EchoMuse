"""
HV-474: upstream #1445 (two ways of scoring) and #1448 (the wake word's own
tail cannot open the gate), on the Dots named in speech_gate_fixes_devices and
no others.

The first half is upstream's tests against the house gate, which releases
everything it held. The second half is the trial: who is in it, and that a Dot
outside it is scored, gated and logged exactly as before.
"""

import asyncio
import logging
import re
import time
from pathlib import Path

import numpy as np
import pytest

import _oww_stub
import _sources
import em_listen
import em_speechgate as sg
import em_wakeverify

_oww_stub.install()
try:
    import em_controller
    import em_esphome
    import em_player
    import em_timers  # noqa: F401  (the dismiss listen, read as source below)
finally:
    _oww_stub.uninstall()

LIVING = "G090LF1073051TKD"
KITCHEN = "G090LF11747306JA"


class _Session:
    """Stub ONNX session: probability = mean |x| of the chunk."""

    def __init__(self):
        self.chunks = []

    def run(self, _outs, feeds):
        x = feeds["input"]
        self.chunks.append(x[0].copy())
        return [np.array([[float(np.abs(x).mean())]]), feeds["h"] + 1.0, feeds["c"]]


# ── Two ways of scoring (upstream #1445) ──────────────────────────────────────

def test_the_quiet_way_scores_512_samples_carried_across_frames():
    """1280 is not a whole number of 512s: 2, 3, 2, 3 chunks a frame, with
    nothing skipped or scored twice."""
    sess = _Session()
    v = sg.Silero(sess, sg.QUIET)
    pcm = np.arange(1280 * 4, dtype=np.int16)
    counts = []
    for i in range(4):
        before = len(sess.chunks)
        v.prob(pcm[i * 1280:(i + 1) * 1280].tobytes())
        counts.append(len(sess.chunks) - before)
    assert counts == [2, 3, 2, 3]
    assert all(len(c) == 512 for c in sess.chunks)
    assert np.allclose(np.concatenate(sess.chunks), pcm / 32767.0)


def test_the_quiet_way_takes_the_best_chunk_not_the_mean():
    x = np.zeros(1280, dtype=np.int16)
    x[:512] = 16384
    assert abs(sg.Silero(_Session(), sg.QUIET).prob(x.tobytes()) - 0.5) < 1e-3
    assert sg.Silero(_Session()).prob(x.tobytes()) < 0.25


def test_sensitive_only_when_the_echo_was_silent():
    assert sg.scoring_for(playing=False, since_spoke_s=None) == sg.QUIET
    assert sg.scoring_for(playing=False, since_spoke_s=sg.SETTLE_S) == sg.QUIET
    assert sg.scoring_for(playing=True, since_spoke_s=None) == sg.RESIDUE
    assert sg.scoring_for(playing=False, since_spoke_s=0.3) == sg.RESIDUE


class _Dev:
    """What Device.speech_scoring reads, without building a Device."""
    device_id = LIVING
    speaking = False
    speaker_busy = 0
    spoke_at = None
    sendspin = None


def _scoring(monkeypatch, reported="idle", **kw):
    monkeypatch.setattr(em_player, "reported_state", lambda _id: reported)
    d = _Dev()
    for k, v in kw.items():
        setattr(d, k, v)
    return em_controller.Device.speech_scoring(d)


def test_every_sound_the_echo_makes_keeps_the_old_way(monkeypatch):
    assert _scoring(monkeypatch) == sg.QUIET
    assert _scoring(monkeypatch, sendspin={"state": "connected"}) == sg.QUIET
    assert _scoring(monkeypatch, spoke_at=time.monotonic() - 60) == sg.QUIET
    # Music the turn has itself paused still reads as playing here.
    assert _scoring(monkeypatch, reported=em_player.PLAYING) == sg.RESIDUE
    assert _scoring(monkeypatch, sendspin={"state": "playing"}) == sg.RESIDUE
    assert _scoring(monkeypatch, speaking=True) == sg.RESIDUE
    assert _scoring(monkeypatch, speaker_busy=1) == sg.RESIDUE
    assert _scoring(monkeypatch, spoke_at=time.monotonic()) == sg.RESIDUE


def test_the_end_of_a_reply_is_noted_where_speaking_clears(monkeypatch):
    async def pushed(_device):
        pass
    monkeypatch.setattr(em_controller, "_push_device_state", pushed)
    d = _Dev()
    d.thinking = False

    async def main():
        await em_controller.Device._set_speaking(d, False)   # already clear
        assert d.spoke_at is None
        await em_controller.Device._set_speaking(d, True)
        assert d.spoke_at is None
        await em_controller.Device._set_speaking(d, False)
    asyncio.run(main())
    assert time.monotonic() - d.spoke_at < 5


def test_a_quiet_room_is_scored_louder_and_a_noisy_one_is_not():
    def db(how, floor_db):
        return 20 * np.log10(sg.gain_for(how, 10 ** (floor_db / 20)))
    assert abs(db(sg.QUIET, -49) - 4) < 0.01
    assert abs(db(sg.QUIET, -70) - sg.QUIET_GAIN_MAX_DB) < 0.01
    assert db(sg.QUIET, sg.QUIET_FLOOR_DBFS) == pytest.approx(0, abs=1e-9)
    assert db(sg.QUIET, -39) == 0
    assert db(sg.RESIDUE, -60) == 0                 # music turns are untouched
    assert sg.gain_for(sg.QUIET, 0.0) == 1.0        # floor not measured yet


def test_the_gain_reaches_the_model_and_never_the_audio_sent():
    x = (np.ones(1280) * 8192).astype(np.int16).tobytes()
    assert abs(sg.Silero(_Session(), sg.QUIET, 2.0).prob(x) - 0.5) < 1e-3
    assert abs(sg.Silero(_Session(), sg.QUIET, 100.0).prob(x) - 1.0) < 1e-3   # clipped
    assert sg.SpeechGate().push(x, 0.9) == [x]


# ── The wake word's own tail (upstream #1448) ─────────────────────────────────

# A silent wake, live on upstream's 15LE: it opened on the fifth frame.
FADES = (0.04, 0.56, 0.65, 0.72, 0.63, 0.58, 0.50, 0.40, 0.32, 0.31)


def test_the_wake_words_tail_cannot_open_the_gate():
    g = sg.SpeechGate(skip=4)
    assert [g.push(b"x", p) for p in FADES] == [[]] * len(FADES)
    assert not g.open and g.peak == 0.63       # never what the tail itself scored
    assert "peak 0.63 < 0.80" in g.summary()   # not "0.63 < 0.50"


def test_the_bar_is_the_usual_one_once_the_tail_has_faded():
    g = sg.SpeechGate(skip=4)
    assert [bool(g.push(b"x", 0.55)) for _ in range(9)] == [False] * 8 + [True]
    assert sg.SpeechGate().push(b"x", 0.55)    # no tail, no higher bar


def test_a_command_run_on_from_the_wake_word_is_sent_whole():
    g = sg.SpeechGate(skip=4)
    out = [g.push(bytes([i]), 0.9) for i in range(6)]
    assert out == [[], [], [], [], [bytes([i]) for i in range(5)], [bytes([5])]]


def test_only_an_untrimmed_session_the_echo_opened_has_a_tail():
    assert sg.tail_frames(7) == sg.WAKE_TAIL_FRAMES
    assert sg.tail_frames(None) == 0
    assert sg.tail_frames(7, trimmed=True) == 0


def test_the_tail_is_as_long_as_the_echos_lead():
    go = (Path(__file__).resolve().parents[2] / "device/internal/listen/listen.go").read_text()
    lead = int(re.search(r"WakeLead = (\d+) \* time.Millisecond", go).group(1))
    assert (sg.WAKE_TAIL_FRAMES - 1) * 80 < lead <= sg.WAKE_TAIL_FRAMES * 80


# ── The tail and the house near-miss release ──────────────────────────────────

def test_the_tail_and_its_fade_cannot_open_the_gate_as_a_near_miss():
    g = sg.SpeechGate(near_miss=True, skip=4)
    fade = (0.45, 0.48, 0.49, 0.44, 0.42, 0.40, 0.35, 0.30)
    assert [g.push(b"x", p) for p in fade] == [[]] * 8
    # Nor later: the room after it is not a near miss because the tail was.
    assert [g.push(b"x", 0.05) for _ in range(20)] == [[]] * 20
    assert not g.open and not g.near_miss_sent


@pytest.mark.parametrize("faded", [0.40, 0.63])
def test_near_miss_speech_after_the_tail_is_still_sent_whole(faded, caplog):
    """0.63 is over the threshold: one peak for both would never again be
    under it, and the near-miss release would be off for the whole turn."""
    caplog.set_level(logging.INFO, logger="echomuse")
    g = sg.SpeechGate(near_miss=True, skip=4)
    for i in range(8):
        assert g.push(bytes([i]), faded) == []
    assert g.push(bytes([8]), 0.30) == [bytes([i]) for i in range(9)]
    assert g.near_miss_sent
    assert "gate near-miss sent 0.30" in caplog.text


def test_the_dots_own_threshold_holds_above_the_fade_bar_and_after_it():
    low = sg.SpeechGate(threshold=0.3, skip=4)
    assert [bool(low.push(b"x", 0.35)) for _ in range(9)] == [False] * 8 + [True]
    high = sg.SpeechGate(threshold=0.9, skip=4)
    assert [bool(high.push(b"x", 0.85)) for _ in range(12)] == [False] * 12


# ── Who is in the trial ───────────────────────────────────────────────────────

class _Id:
    def __init__(self, device_id):
        self.device_id = device_id


@pytest.mark.parametrize("raw,want", [
    (None, set()), ("", set()), ("  ", set()), (" , ,, ", set()),
    (LIVING, {LIVING.lower()}),
    (f" {LIVING} ,Kitchen Dot,", {LIVING.lower(), "kitchen dot"}),
])
def test_the_option_parses(raw, want):
    env = {} if raw is None else {sg.ENV_FIXES_DEVICES: raw}
    assert sg.fixes_devices(env) == want


def test_a_dot_is_listed_by_its_whole_id_or_its_whole_label():
    def on(raw, device_id=LIVING, label="Living Room Dot"):
        return sg.in_trial(_Id(device_id), label, {sg.ENV_FIXES_DEVICES: raw})
    assert on(LIVING) and on(LIVING.lower()) and on("living room dot")
    assert on(f"{KITCHEN}, {LIVING}")
    assert not on("")
    assert not on(KITCHEN)
    assert not on(LIVING[:-1]) and not on("Living Room") and not on("*")
    # No id and no label is nobody, whatever the option holds.
    assert not on(",", device_id="", label="")


def test_the_option_defaults_to_nobody_and_reaches_the_controller(monkeypatch):
    import em_start
    import yaml
    cfg = yaml.safe_load((Path(__file__).resolve().parents[1] / "config.yaml").read_text())
    assert cfg["options"]["speech_gate_fixes_devices"] == ""
    assert em_start.OPTION_ENV_VARS["speech_gate_fixes_devices"] == sg.ENV_FIXES_DEVICES
    monkeypatch.delenv(sg.ENV_FIXES_DEVICES, raising=False)
    em_start.apply_options({"speech_gate_fixes_devices": ""})
    assert sg.fixes_devices() == frozenset()


# ── A whole turn, in the trial and out of it ──────────────────────────────────

class _TurnDev:
    """What _stream_mic_audio reads of a Dot."""

    def __init__(self, device_id, session=None, trimmed=False):
        self.device_id = device_id
        self.voice_queue = asyncio.Queue()
        self.cancel_event = asyncio.Event()
        self.noise_floor = 10 ** (-49 / 20)
        self.listen_session = session
        self.listen_router = em_listen.SessionRouter()
        if trimmed:
            self.listen_router.set_trim(session, em_listen.PersonalTailTrim(-60.0, 600))
        self.asked = 0

    def speech_scoring(self):
        self.asked += 1
        return sg.QUIET

    async def beam_lock(self):
        pass


def _turn(monkeypatch, caplog, dev, scores, *, listed=LIVING, near=False):
    """Run one turn on scripted scores; (frames sent to HA, gate log lines)."""
    monkeypatch.setenv(sg.ENV_FIXES_DEVICES, listed)
    monkeypatch.setattr(sg, "_get_session", _Session)
    monkeypatch.setattr(em_wakeverify, "consume_accept", lambda _id: near)
    left = iter(scores)
    monkeypatch.setattr(sg.Silero, "prob", lambda self, frame: next(left))
    caplog.set_level(logging.INFO, logger="echomuse")
    caplog.clear()
    s = em_esphome.EchoMuseSatellite(
        device_id=dev.device_id, label="Test Dot", mac_address="02:EC:00:00:00:01",
        oww_model_id="hey_jarvis_v0.1", on_disconnected_cb=lambda *_: None,
        oww_model_info=None)
    s._turn_active = True
    sent = bytearray()
    monkeypatch.setattr(s, "_send_one", lambda msg: sent.extend(msg.data))

    async def main():
        for i in range(len(scores)):
            dev.voice_queue.put_nowait(np.full(1280, i, dtype=np.int16).tobytes())
        dev.voice_queue.put_nowait(em_esphome.VAD_SENTINEL_END)
        await s._stream_mic_audio(dev, preroll_discard=0)
        await asyncio.sleep(0)
    asyncio.run(main())
    lines = [r.getMessage() for r in caplog.records
             if "Speech gate" in r.getMessage() or "near-miss" in r.getMessage()]
    return len(sent) // 2560, [re.sub(r"^\[[^]]*\] ", "", line) for line in lines]


@pytest.mark.parametrize("listed", ["", LIVING])
def test_a_dot_outside_the_trial_is_gated_and_logged_as_before(monkeypatch, caplog, listed):
    dev = _TurnDev(KITCHEN, session=7)
    # The wake tail opens it, as today, and the line is today's to the letter.
    assert _turn(monkeypatch, caplog, dev, [0.1, 0.56, 0.1], listed=listed) == (
        3, ["Speech gate opened at frame 1 (+80ms), p=0.56"])
    assert _turn(monkeypatch, caplog, dev, [0.1, 0.3, 0.1], listed=listed, near=True) == (
        3, ["gate near-miss sent 0.30", "Speech gate opened at frame 1 (+80ms), p=0.30"])
    assert _turn(monkeypatch, caplog, dev, [0.1, 0.3, 0.1], listed=listed) == (
        0, ["Speech gate never opened: 3 frames held, peak 0.30 < 0.50, nothing sent to HA"])
    assert dev.asked == 0                       # never even asked how to score


def test_a_dot_outside_the_trial_gets_the_old_scorer(monkeypatch):
    monkeypatch.setenv(sg.ENV_FIXES_DEVICES, LIVING)
    monkeypatch.setattr(sg, "_get_session", _Session)
    monkeypatch.setattr(em_wakeverify, "consume_accept", lambda _id: False)
    dev = _TurnDev(KITCHEN, session=7)
    vad = sg.scorer_for(dev, "Kitchen Dot")
    assert (vad.scoring, vad.gain, vad.trial, vad._chunk) == (sg.RESIDUE, 1.0, False, sg.CHUNK)
    gate = sg.gate_for(dev, vad)
    assert gate.skip == 0 and gate.note() == ""


def _old_push(threshold, near_miss, probs):
    """The gate as it was at 924b29e: which frame released it, and how."""
    peak = 0.0
    for i, p in enumerate(probs):
        peak = max(peak, p)
        if p >= threshold:
            return i, False
        if near_miss and sg.NEAR_MISS <= peak < threshold:
            return i, True
    return None, False


@pytest.mark.parametrize("near", [False, True])
@pytest.mark.parametrize("threshold", [0.2, 0.5, 0.8])
def test_the_default_gate_opens_exactly_where_the_old_one_did(threshold, near):
    rng = np.random.default_rng(474)
    for _ in range(300):
        probs = (rng.random(20) ** 3).tolist()
        g = sg.SpeechGate(threshold=threshold, near_miss=near)
        sent = [len(g.push(b"x", p)) for p in probs]
        at, missed = _old_push(threshold, near, probs)
        want = [0] * 20 if at is None else [0] * at + [at + 1] + [1] * (19 - at)
        assert sent == want and g.near_miss_sent is missed


def test_a_trial_turn_holds_the_tail_and_says_how_it_was_scored(monkeypatch, caplog):
    note = "[trial scoring=quiet gain=x1.6 tail_skip={} near_miss={}]"
    dev = _TurnDev(LIVING, session=7)
    sent, lines = _turn(monkeypatch, caplog, dev, FADES, near=True)
    # Held through the tail and its fade; 0.32 after them is a near miss.
    assert sent == 10 and lines == [
        "gate near-miss sent 0.32",
        "Speech gate opened at frame 8 (+640ms), p=0.32 " + note.format(4, "sent")]
    assert _turn(monkeypatch, caplog, dev, FADES) == (0, [
        "Speech gate never opened: 10 frames held, peak 0.63 < 0.80, nothing sent to HA "
        + note.format(4, "no")])
    assert _turn(monkeypatch, caplog, dev, [0.9] * 6) == (
        6, ["Speech gate opened at frame 4 (+320ms), p=0.90 " + note.format(4, "no")])
    # By label too, and a turn with no session (button, follow-up) has no tail.
    assert _turn(monkeypatch, caplog, _TurnDev(LIVING), [0.6], listed="test dot") == (
        1, ["Speech gate opened at frame 0 (+0ms), p=0.60 " + note.format(0, "no")])


def test_a_personal_wakes_trimmed_session_is_not_skipped_twice(monkeypatch, caplog):
    sent, lines = _turn(monkeypatch, caplog, _TurnDev(LIVING, 7, trimmed=True), [0.9, 0.9])
    assert sent == 2 and "opened at frame 0" in lines[0] and "tail_skip=0" in lines[0]


def test_a_trial_turn_without_the_model_streams_ungated(monkeypatch):
    monkeypatch.setenv(sg.ENV_FIXES_DEVICES, LIVING)
    monkeypatch.setattr(sg, "_get_session", lambda: None)
    dev = _TurnDev(LIVING, session=7)
    assert sg.scorer_for(dev) is None and sg.gate_for(dev, None) is None


def test_speech_over_a_ringing_timer_is_scored_as_before(monkeypatch):
    body = _sources.code_only(_sources.def_source("_dismiss_by_speech"))
    assert "em_speechgate.new_turn()" in body
    monkeypatch.setattr(sg, "_get_session", _Session)
    vad = sg.new_turn()
    assert (vad.scoring, vad.gain) == (sg.RESIDUE, 1.0)
