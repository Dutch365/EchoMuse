"""
A barge-in that stops a reply also takes the turn (HV-389).

Garage, 2026-12-27 11:33:09 (contest 9): "Hey Leo" over a reply scored 0.532
against a barge-in bar of 0.25. Playback stopped, nearest-mode arbitration
flagged the only claim as echo because the Dot was playing, and nobody
listened. These run the real `_claim_wake` and the real arbiter in nearest
mode; only Home Assistant, the socket and the database are stand-ins.
"""

import asyncio
import types

import pytest

import _oww_stub

_oww_stub.install()

import em_arbiter  # noqa: E402 — must follow the stub
import em_controller  # noqa: E402
import em_listen  # noqa: E402
import em_oww_models  # noqa: E402
import em_reliability  # noqa: E402
import em_state  # noqa: E402

GARAGE, KITCHEN = "G090LF118373032L", "G090LF09646219E5"
SESSION = 2


@pytest.fixture(autouse=True, scope="module")
def _drop_the_stub():
    yield
    _oww_stub.uninstall()


# ── The decision ─────────────────────────────────────────────────────────────

def _barge(barge_score=0.532, **kw):
    """Contest 9's claim: level, floor and flags as the log recorded them."""
    base = dict(heard=1.0, device_id=GARAGE, level=-47.3, floor_db=-68.5,
                over_playback=True, barge_score=barge_score)
    return em_arbiter.Claim(**{**base, **kw})


def _clean(**kw):
    base = dict(heard=1.05, device_id=KITCHEN, level=-50.0, floor_db=-75.0, score=0.9)
    return em_arbiter.Claim(**{**base, **kw})


def test_contest_9_goes_to_the_dot_that_was_interrupted():
    won, why = em_arbiter.pick_nearest([_barge()])
    assert (won.device_id, why) == (GARAGE, "barge")


def test_a_barge_at_the_default_bar_is_not_refused():
    # No band where the default barge-in bar stops the reply and then nobody
    # listens. The two defaults move together.
    import em_db
    assert em_arbiter.BARGE_TURN_MIN_SCORE <= em_db.DEFAULT_DEVICE_CONFIG["bargeInThreshold"]
    assert em_arbiter.pick_nearest([_barge(em_arbiter.BARGE_TURN_MIN_SCORE)])[1] == "barge"


def test_the_dots_own_reply_still_takes_nothing():
    # 0.184: the highest a reply has scored against itself (em_barge).
    assert em_arbiter.pick_nearest([_barge(0.184)]) == (None, "all_echo")
    # A level sitting on a known playback level is the speaker, at any score.
    assert em_arbiter.pick_nearest([_barge(0.9, playback_ref=-46.0)]) == (None, "all_echo")
    # Leo's own voice, matched by voice.
    assert em_arbiter.pick_nearest([_barge(0.9, leo_self=True)]) == (None, "leo_self")


def test_an_ordinary_wake_over_playback_keeps_the_solo_bar():
    assert em_arbiter.pick_nearest([_barge(None, score=0.532)]) == (None, "all_echo")
    assert em_arbiter.pick_nearest([_barge(None, score=0.86)])[1] == "only"


@pytest.mark.parametrize("neighbour", [
    _clean(),                                 # clearer than the barging Dot
    _clean(level=-60.0, floor_db=-70.0),      # quieter, but it heard the person
])
def test_a_neighbour_that_heard_the_person_cleanly_wins(neighbour):
    won, _why = em_arbiter.pick_nearest([_barge(), neighbour])
    assert won.device_id == KITCHEN


def test_a_neighbour_that_heard_only_noise_does_not_cancel_the_barge():
    # 1 dB over its own noise and 27 dB quieter: this was echo_no_clean_claim,
    # a second way to stop the reply and listen to nobody.
    won, why = em_arbiter.pick_nearest([_barge(), _clean(level=-74.0)])
    assert (won.device_id, why) == (GARAGE, "barge")


def test_two_dots_interrupted_at_once_give_one_turn():
    won, why = em_arbiter.pick_nearest(
        [_barge(), _barge(0.4, device_id=KITCHEN, level=-40.0)])
    assert (won.device_id, why) == (KITCHEN, "barge")


# ── The controller path ──────────────────────────────────────────────────────

def _device(device_id, sent, monkeypatch):
    d = em_controller.Device(device_id, "10.0.0.1", [], None)
    d.barge_in_enabled = True
    d.barge_threshold = 0.25
    d.wake_arb_ms = 700
    # -68.5 dBFS once the mic gain is divided out, as contest 9 logged.
    d.noise_floor = 10 ** ((-68.5 + d.mic_gain_db) / 20)

    async def send_control(msg):
        sent.append((device_id, msg["type"]))

    monkeypatch.setattr(d, "send_control", send_control)
    monkeypatch.setitem(em_state.devices, device_id, d)
    return d


@pytest.fixture
def house(monkeypatch):
    """Two Dots in nearest mode, as the live fleet runs. (garage, kitchen, sent)"""
    monkeypatch.setenv("EM_ARBITRATION_MODE", "nearest")
    monkeypatch.setenv("EM_WAKE_ARBITRATION_LOG", "")
    monkeypatch.setattr(em_state, "wake_arbiter", em_arbiter.WakeArbiter())
    monkeypatch.setattr(em_state, "devices", {})
    monkeypatch.setattr(em_controller.em_dbwriter, "submit", lambda *_a, **_k: None)
    monkeypatch.setattr(em_controller.esphome, "can_serve_turn", lambda _id: True)
    monkeypatch.setattr(em_controller.esphome, "abort_ha_run", lambda _id: None)
    monkeypatch.setattr(em_controller.esphome, "note_barged", lambda _id: None)
    em_reliability.reset()
    sent = []
    yield (_device(GARAGE, sent, monkeypatch), _device(KITCHEN, sent, monkeypatch), sent)
    em_reliability.reset()


def _wake(score=0.532, **kw):
    return {"session": SESSION, "score": score, "threshold": 0.25, "floor": None,
            "age_ms": 33, "arrived": asyncio.get_running_loop().time(),
            "captured_mono": None, "level": -47.3, "peak": -39.1, "barge": True, **kw}


def test_a_private_barge_opens_the_listen_session(house):
    garage, _kitchen, sent = house
    garage.speaking = True

    async def scenario():
        now = asyncio.get_running_loop().time()
        garage.listen_router.frame(SESSION, b"\x01\x00" * 1280, now)
        await em_controller._private_barge(garage, _wake())

    asyncio.run(scenario())

    assert em_state.wake_arbiter.last_nearest == (GARAGE, "barge")
    assert garage.barge_detected and not garage.barge_ceded
    assert garage.cancel_event.is_set()
    assert garage.listen_session == SESSION
    assert garage.voice_queue.qsize() == 1  # the words said since the wake
    assert sent == [(GARAGE, "speaker_flush"), (GARAGE, "listen_ack")]


def test_a_private_barge_from_its_own_voice_only_stops(house):
    garage, _kitchen, sent = house
    garage.speaking = True

    asyncio.run(_run_barge(garage, score=0.184))

    assert garage.barge_ceded
    assert garage.listen_session is None
    assert (GARAGE, "listen_ack") not in sent
    assert (GARAGE, "listen_close") in sent


async def _run_barge(device, **kw):
    await em_controller._private_barge(device, _wake(**kw))


def test_a_private_barge_yields_to_a_neighbour_that_heard_it_cleanly(house):
    garage, kitchen, sent = house
    garage.speaking = True

    async def scenario():
        now = asyncio.get_running_loop().time()
        won, _ = await asyncio.gather(
            em_controller._claim_wake(kitchen, now, (-45.0, -38.0), by="device", score=0.99),
            em_controller._private_barge(garage, _wake()))
        return won

    assert asyncio.run(scenario()) == KITCHEN
    assert garage.barge_ceded and garage.cancel_event.is_set()
    assert (GARAGE, "speaker_flush") in sent and (GARAGE, "listen_ack") not in sent


def test_the_turn_loop_starts_the_interrupting_turn(house, monkeypatch):
    """End to end from the reply to the next turn: the second turn is the
    barge-in one, and it has the words spoken since the wake."""
    garage, _kitchen, _sent = house
    garage.capabilities = ["mic", "oww_local_only"]
    garage.oww_on_device, garage.listen_reported = "on", "local"
    turns = []

    async def nothing(*_a, **_k):
        return None

    async def trigger_voice_turn(device, trigger_label, **_k):
        turns.append((trigger_label, device.listen_session, device.voice_queue.qsize()))
        if len(turns) == 1:
            device.speaking = True
            await device.cancel_event.wait()
            device.speaking = False
        return False

    monkeypatch.setattr(em_controller.esphome, "trigger_voice_turn", trigger_voice_turn)
    monkeypatch.setattr(em_controller.em_player, "interrupt", nothing)
    monkeypatch.setattr(em_controller.em_player, "resume_interrupted", nothing)
    monkeypatch.setattr(em_controller.em_noreply, "play", nothing)
    monkeypatch.setattr(em_controller, "_push_device_state", nothing)

    async def scenario():
        turn = asyncio.create_task(em_controller._run_voice_locked(
            garage, trigger_label="wakeword-dev(1.000)", is_wakeword=True))
        while not garage.speaking:
            await asyncio.sleep(0.005)
        garage.listen_router.frame(
            SESSION, b"\x01\x00" * 1280, asyncio.get_running_loop().time())
        await _run_barge(garage)
        await asyncio.wait_for(turn, 5)

    asyncio.run(scenario())

    assert turns[1:] == [("barge-in", SESSION, 1)]


# ── The stream path ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("scores, taken", [
    ([0.532, 0.532], True),
    ([0.184, 0.184], False),  # over a bar somebody set to 0.1: its own voice
])
def test_the_stream_watcher_takes_the_turn_it_stopped(house, monkeypatch, scores, taken):
    garage, _kitchen, sent = house
    garage.barge_threshold = min(0.25, scores[0] - 0.01)
    key = em_oww_models.prediction_key(garage.oww_model)
    left = [0.0] * 3 + scores
    model = types.SimpleNamespace(predict=lambda _s: {key: left.pop(0)}, reset=lambda: None)

    async def acquire(*_a, **_k):
        return model

    monkeypatch.setattr(em_controller, "_acquire_barge_model", acquire)
    monkeypatch.setattr(em_controller.em_oww_warmup, "WarmupGate",
                        lambda: types.SimpleNamespace(feed=lambda: True, progress=lambda: ""))

    async def scenario():
        playing = asyncio.Event()
        playing.set()
        watcher = asyncio.create_task(em_controller._barge_watcher(garage, playing))
        await asyncio.sleep(0.05)  # it drains what was queued before it started
        for _ in range(5):
            now = asyncio.get_running_loop().time()
            garage.voice_queue.put_nowait(em_listen.Frame(
                b"\x00\x08" * (em_controller.CHUNK_BYTES // 2), now))
        await asyncio.wait_for(watcher, 5)

    asyncio.run(scenario())

    assert garage.barge_detected and garage.cancel_event.is_set()
    assert garage.barge_ceded is not taken
    assert em_state.wake_arbiter.last_nearest == (
        (GARAGE, "barge") if taken else (None, "all_echo"))
    assert (GARAGE, "speaker_flush") in sent
