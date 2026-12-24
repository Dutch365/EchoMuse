"""
HV-389: every wake word barges in, not only Hey Leo.

An extra's wake during a turn is driven through the real `_private_barge`, the
real turn loop (`_run_voice_locked`) and the real `esphome.trigger_voice_turn`,
with a fake satellite, checker and arbiter. What must hold:

- the reply is cut before anything is asked, whichever word it was;
- a personal phrase's interrupting turn starts only once its person is
  confirmed, and never on a timeout, an error or no checker at all;
- a rejected one leaves no turn, and while thinking leaves the running turn;
- the turn that follows carries the model and phrase that fired.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest

import _oww_stub
from test_personal_wake_turn import (  # noqa: F401 — fixtures used by name
    ACCEPT, MERMAID, _device, _drop_the_stub, _ev, _kinds, env, late_ring,
)

_oww_stub.install()

import em_controller  # noqa: E402
import em_multiwake  # noqa: E402
import em_state  # noqa: E402
import em_wakeverify  # noqa: E402

REAL_TURN = em_controller._run_voice_locked
HOUSE_EXTRA = {"model": "hey_computer", "threshold": 0.6, "personal": False}
REJECT = {"accept": False, "person_ok": False, "why": "not_caycay"}


@pytest.fixture
def barge(env, monkeypatch, tmp_path):
    timeline, state = env
    monkeypatch.setattr(em_multiwake, "_pushed", {"girls_room": [MERMAID, HOUSE_EXTRA]})
    monkeypatch.setattr(em_wakeverify, "last_decision", {})
    log = tmp_path / "personal-wake.jsonl"
    monkeypatch.setenv(em_multiwake.ENV_LOG, str(log))
    d = _device(timeline)
    d.barge_in_enabled = True
    for name in ("abort_ha_run", "cancel_voice_turn", "note_barged"):
        monkeypatch.setattr(em_controller.esphome, name,
                            lambda *a, _n=name, **k: timeline.append((d.device_id, {"type": _n})))
    em_state.devices[d.device_id] = d
    em_state.devices["bystander"] = _device([], "bystander")
    rows = lambda: [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []  # noqa: E731
    return SimpleNamespace(timeline=timeline, state=state, d=d, rows=rows,
                           kinds=lambda: _kinds(timeline))


def _barge(b, phase, **ev):
    b.d.speaking, b.d.thinking = phase == "playback", phase == "thinking"

    async def go():
        await em_controller._private_barge(b.d, _ev(**ev))
    asyncio.run(go())


# ── The cut and the check ────────────────────────────────────────────────────

def test_a_personal_barge_cuts_first_then_checks_then_acks(barge):
    _barge(barge, "playback", model="hey_princess_mermaid", score=0.9, threshold=0.25)
    assert barge.kinds() == ["note_barged", "speaker_flush", "ring",
                             "claim:hey princess mermaid", "verify:accept",
                             "listen_ack:", "abort_ha_run"]
    d = barge.d
    assert d.barge_detected and not d.barge_ceded and d.cancel_event.is_set()
    assert d.barge_decided.is_set() and d.listen_session == 7
    assert d.last_wake == {"model": "hey_princess_mermaid", "score": 0.9, "threshold": 0.25,
                           "noise_floor": 0.0, "phrase": "hey princess mermaid",
                           "personal": True}
    payload, _ = barge.state["posts"][0]
    assert (payload["model"], payload["personal"]) == ("hey_princess_mermaid", "1")
    (claim,) = barge.state["claims"]
    assert claim["score"] == pytest.approx(0.9 / 0.65), "its own bar, not the barge bar"
    (row,) = barge.rows()
    assert (row["decision"], row["why"], row["ring"]) == ("accept", "barge-in", "early")
    # Its audio goes through the tail trim, so "-maid" never reaches HA.
    assert d.listen_router.trim_of(7) is not None


def test_with_the_early_ring_off_the_check_comes_before_any_ring(barge, late_ring):
    _barge(barge, "playback", model="hey_princess_mermaid")
    assert "ring" not in barge.kinds()


@pytest.mark.parametrize("verdict", [REJECT, {"accept": True}, asyncio.TimeoutError, {"x": 1}])
def test_a_rejected_barge_over_a_reply_stays_cut_and_starts_nothing(barge, verdict):
    barge.state["verdict"] = verdict
    _barge(barge, "playback", model="hey_princess_mermaid")
    kinds = barge.kinds()
    assert kinds[:2] == ["note_barged", "speaker_flush"]
    assert kinds[-2:] == ["listen_close:rejected", "abort_ha_run"]
    assert "listen_ack:" not in kinds
    d = barge.d
    assert d.barge_ceded and d.cancel_event.is_set() and d.barge_decided.is_set()
    assert d.last_wake is None and d.listen_session is None and d.barge_no_ha is None
    assert barge.rows()[0]["decision"] == "reject"


@pytest.mark.parametrize("why", ["no checker", "no clip"])
def test_a_barge_nobody_can_vouch_for_is_rejected(barge, monkeypatch, why):
    if why == "no checker":
        monkeypatch.setattr(em_wakeverify, "_cached", em_wakeverify.Settings(url=""))
    _barge(barge, "playback", model="hey_princess_mermaid",
           preroll=None if why == "no clip" else b"\x00\x01" * 800)
    assert barge.d.barge_ceded and "listen_ack:" not in barge.kinds()
    assert barge.state["posts"] == []


def test_a_rejected_barge_while_thinking_leaves_the_turn_alone(barge):
    barge.state["verdict"] = REJECT
    _barge(barge, "thinking", model="hey_princess_mermaid")
    assert [k for k in barge.kinds() if not k.startswith(("claim", "verify"))] == \
        ["listen_close:rejected"]
    d = barge.d
    assert not (d.barge_detected or d.barge_ceded or d.cancel_event.is_set())
    assert d.barge_decided.is_set()


def test_an_accepted_barge_while_thinking_cancels_the_turn(barge):
    _barge(barge, "thinking", model="hey_princess_mermaid")
    kinds = barge.kinds()
    assert "speaker_flush" not in kinds and "ring" not in kinds
    assert kinds.index("verify:accept") < kinds.index("listen_ack:") < \
        kinds.index("cancel_voice_turn")
    assert barge.d.last_wake["phrase"] == "hey princess mermaid"


def test_a_reply_that_starts_during_the_check_is_cut_once_accepted(barge, monkeypatch):
    async def post(url, payload, timeout_s):
        barge.d.speaking = True
        return 200, ACCEPT
    monkeypatch.setattr(em_wakeverify, "post_json", post)
    _barge(barge, "thinking", model="hey_princess_mermaid")
    kinds = barge.kinds()
    assert kinds.index("speaker_flush") < kinds.index("listen_ack:")
    assert kinds[-1] == "abort_ha_run"


@pytest.mark.parametrize("phase", ["playback", "thinking"])
def test_a_non_personal_extra_barges_as_hey_leo_does_unchecked(barge, phase):
    _barge(barge, phase, model="hey_computer")
    assert barge.state["posts"] == []
    assert "listen_ack:" in barge.kinds() and barge.d.barge_detected
    assert barge.d.last_wake["model"] == "hey_computer"
    assert barge.rows() == [], "personal wakes only"


def test_hey_leos_barge_is_unchanged(barge):
    _barge(barge, "playback", model=None, score=0.9, threshold=0.25)
    assert barge.kinds() == ["note_barged", "speaker_flush", "claim:house",
                             "listen_ack:", "abort_ha_run"]
    assert barge.state["claims"] == [{"device": "girls_room", "score": None, "phrase": ""}]
    assert barge.state["posts"] == [] and barge.d.listen_router.trim_of(7) is None


@pytest.mark.parametrize("off", ["barge", "unknown", "listening"])
def test_what_is_still_declined(barge, monkeypatch, off):
    phase = "playback"
    if off == "barge":
        barge.d.barge_in_enabled = False
    elif off == "unknown":
        monkeypatch.setattr(em_multiwake, "_pushed", {})
    else:
        phase = "listening"
    _barge(barge, phase, model="hey_princess_mermaid")
    assert barge.kinds() == [f"listen_close:{'unknown_model' if off == 'unknown' else 'busy'}"]
    assert not barge.d.barge_detected


def test_a_barge_another_echo_won_stands_down_and_drops_its_accept(barge):
    barge.state["winner"] = "bystander"
    _barge(barge, "playback", model="hey_princess_mermaid")
    assert "listen_close:ceded" in barge.kinds() and barge.d.barge_ceded
    assert not em_wakeverify.accepted("girls_room")
    assert barge.rows()[0]["decision"] == "ceded"


@pytest.mark.parametrize("verdict,recorded", [(ACCEPT, True), (REJECT, False)])
def test_with_no_ha_only_a_vouched_barge_is_recorded(barge, verdict, recorded):
    barge.state["serves"], barge.state["verdict"] = False, verdict
    _barge(barge, "playback", model="hey_princess_mermaid")
    assert barge.d.barge_ceded and (barge.d.barge_no_ha is not None) is recorded


def test_the_check_is_always_answered_before_the_turn_loop_gives_up():
    # Past BARGE_DECISION_TIMEOUT_S the loop acts on the barge as it stands,
    # which would be a personal turn nobody vouched for.
    assert em_wakeverify.PERSONAL_TIMEOUT_MAX_MS / 1000 < em_controller.BARGE_DECISION_TIMEOUT_S


# ── The whole hand-off, to what Home Assistant is told ───────────────────────

@pytest.mark.parametrize("model,verdict,turns", [
    ("hey_princess_mermaid", ACCEPT,
     [("hey_leo_v6", "wakeword"), ("hey_princess_mermaid", "barge-in")]),
    ("hey_princess_mermaid", REJECT, [("hey_leo_v6", "wakeword")]),
    (None, ACCEPT, [("hey_leo_v6", "wakeword"), ("hey_leo_v6", "barge-in")]),
])
@pytest.mark.parametrize("phase", ["playback", "thinking"])
def test_the_interrupting_turn_reaches_the_right_persona(
        barge, monkeypatch, model, verdict, turns, phase):
    barge.state["verdict"] = verdict
    d, seen = barge.d, []
    esphome = em_controller.esphome

    async def nothing(*a, **k):
        return None

    class Satellite:
        oww_model_info = SimpleNamespace(name="Hey Leo")
        _continue_conversation = False

        async def run_esphome_voice_turn(self, *, device, trace, wake_word_phrase, **kw):
            seen.append((trace.wake_info["model"], trace.trigger.split("(")[0], wake_word_phrase))
            if len(seen) > 1:
                return
            # The first turn: the reply is under way when the wake arrives.
            device.speaking, device.thinking = phase == "playback", phase == "thinking"
            running = asyncio.create_task(em_controller._private_barge(
                device, _ev(model=model, score=0.9, threshold=0.25)))
            if phase == "playback":
                # The Echo cut it already, so the turn ends before the check
                # answers; the loop has to wait for that.
                await asyncio.sleep(0.005)
            else:
                await running
            device.speaking = False
            Satellite.barge = running

    satellite = Satellite()
    monkeypatch.setattr(esphome, "get_server",
                        lambda _id: SimpleNamespace(get_satellite=lambda: satellite))
    monkeypatch.setattr(em_controller.em_player, "interrupt", nothing)
    monkeypatch.setattr(em_controller.em_player, "resume_interrupted", nothing)
    monkeypatch.setattr(em_controller, "_push_device_state", nothing)

    async def go():
        d.last_wake = {"model": "hey_leo_v6", "score": 0.9, "threshold": 0.5, "noise_floor": 0.0}
        await REAL_TURN(d, trigger_label="wakeword-dev(0.900)", is_wakeword=True, session=3)
        await Satellite.barge

    asyncio.run(asyncio.wait_for(go(), 10))
    assert [s[:2] for s in seen] == [(m, "wakeword-dev" if t == "wakeword" else t) for m, t in turns]
    assert seen[0][2] == "Hey Leo"
    if len(turns) == 2:
        # The phrase is what home-voice-hub routes on. Hey Leo's barge has
        # always sent none, and still does.
        assert seen[1][2] == ("hey princess mermaid" if model else "")
    assert not d.barge_detected and not d.barge_ceded, "nothing left for the next turn"


# ── A barge that arrives while the turn is being cleaned up ──────────────────

def _satellite(monkeypatch, on_turn):
    """The real trigger_voice_turn over a fake satellite; `on_turn(n, device)`
    is the nth turn's body. Returns what each turn was told."""
    seen = []

    async def nothing(*a, **k):
        return None

    class Satellite:
        oww_model_info = SimpleNamespace(name="Hey Leo")
        _continue_conversation = False

        async def run_esphome_voice_turn(self, *, device, trace, wake_word_phrase, **kw):
            seen.append((trace.trigger.split("(")[0], wake_word_phrase))
            await on_turn(len(seen), device)

    satellite = Satellite()
    monkeypatch.setattr(em_controller.esphome, "get_server",
                        lambda _id: SimpleNamespace(get_satellite=lambda: satellite))
    monkeypatch.setattr(em_controller.em_player, "interrupt", nothing)
    monkeypatch.setattr(em_controller.em_player, "resume_interrupted", nothing)
    monkeypatch.setattr(em_controller, "_push_device_state", nothing)
    return seen


@pytest.mark.parametrize("verdict,accepted", [(ACCEPT, True), (REJECT, False)])
@pytest.mark.parametrize("during", ["mic_stop", "no-reply tone"])
def test_a_barge_during_turn_end_cleanup_waits_for_the_check(
        barge, monkeypatch, verdict, accepted, during):
    d, state = barge.d, {}

    async def post(url, payload, timeout_s):
        # Far longer than what is left of the cleanup.
        await asyncio.sleep(0.1)
        barge.timeline.append(("verify", "accept" if accepted else "reject"))
        return 200, verdict
    monkeypatch.setattr(em_wakeverify, "post_json", post)

    async def interrupted(*a, **k):
        """Playback under way as the turn ends; the barge cuts it."""
        if "task" in state:
            return
        d.speaking = True
        state["task"] = asyncio.create_task(em_controller._private_barge(
            d, _ev(model="hey_princess_mermaid", score=0.9, threshold=0.25)))
        await asyncio.sleep(0.01)
        assert d.barge_detected and not d.barge_decided.is_set()
        d.speaking = False

    if during == "mic_stop":
        monkeypatch.setattr(d, "mic_stop", interrupted)
    else:
        monkeypatch.setattr(em_controller.em_noreply, "play", interrupted)

    async def on_turn(n, device):
        if n == 2:
            barge.timeline.append((d.device_id, {"type": "turn"}))
            state["second"] = (d.listen_session, d.cancel_event.is_set())
    seen = _satellite(monkeypatch, on_turn)

    async def go():
        await REAL_TURN(d, trigger_label="button")
        assert state["task"].done(), "the loop ended ahead of the decision"
        await state["task"]
    asyncio.run(asyncio.wait_for(go(), 10))

    kinds = barge.kinds()
    if accepted:
        assert seen == [("button", ""), ("barge-in", "hey princess mermaid")]
        assert kinds.index("verify:accept") < kinds.index("listen_ack:") < kinds.index("turn")
        assert state["second"] == (7, False), "its own session, and nothing cancelling it"
    else:
        assert seen == [("button", "")]
        assert "listen_ack:" not in kinds and "listen_close:rejected" in kinds
    # Nothing left for the next turn.
    assert d.listen_session is None and d.last_wake is None
    assert not (d.barge_detected or d.barge_ceded or d.cancel_event.is_set())


# ── The phrase belongs to the turn it started ────────────────────────────────

STALE = {"model": "hey_princess_mermaid", "score": 0.9, "threshold": 0.65,
         "noise_floor": 0.0, "phrase": "hey princess mermaid", "personal": True}


def test_a_phrase_that_stopped_a_timer_is_not_sent_by_the_next_button_press(
        barge, monkeypatch):
    d, ringing = barge.d, [barge.d]
    monkeypatch.setattr(em_controller, "_run_voice_locked", REAL_TURN)
    monkeypatch.setattr(em_controller, "_ringing_devices", lambda: list(ringing))
    monkeypatch.setattr(em_controller.em_speechgate, "new_turn", lambda: None)

    async def dismiss(_id):
        ringing.clear()
    monkeypatch.setattr(em_controller.esphome, "dismiss_timer_alarm", dismiss)

    async def on_turn(n, device):
        return None
    seen = _satellite(monkeypatch, on_turn)

    async def go():
        await em_controller._private_wake_turn(d, _ev(model="hey_princess_mermaid"))
        assert seen == [] and ringing == [], "the wake stopped the timer, and ran no turn"
        assert d.last_wake is None
        await REAL_TURN(d, trigger_label="button")
    asyncio.run(asyncio.wait_for(go(), 10))
    assert seen == [("button", "")]


@pytest.mark.parametrize("trigger,phrase", [
    ("button", ""), ("continuation", ""), (em_controller.esphome.CONVERSATION_TRIGGER, ""),
    ("barge-in", "hey princess mermaid"), ("wakeword-dev(0.900)", "hey princess mermaid"),
])
def test_only_a_wake_or_a_barge_names_the_phrase(barge, monkeypatch, trigger, phrase):
    """Whatever is left in last_wake, by any path."""
    async def on_turn(n, device):
        return None
    seen = _satellite(monkeypatch, on_turn)

    async def nothing(*a, **k):
        return None

    async def go():
        barge.d.last_wake = dict(STALE)
        await em_controller.esphome.trigger_voice_turn(
            device=barge.d, on_thinking=nothing, post_turn_play=nothing, trigger_label=trigger)
    asyncio.run(go())
    assert [p for _, p in seen] == [phrase]
