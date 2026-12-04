"""
HV-63: a personal wake phrase on the private-listening path, end to end.

`_private_wake_turn`, `_private_barge` and `_on_oww_wake` are driven for real
with a fake checker, fake arbitration and a fake turn, recording every
control message each Echo is sent:

- accepted: the check answers first, then listen_ack (which is what plays the
  wake sound on the Echo), then the turn, which lights the ring;
- rejected, for every reason: listen_close and nothing else — no listen_ack,
  no ring, no led message at all, no cue, no turn;
- Hey Leo, beside it: exactly the path it always took.

HV-80: with `personal_ring_early` on (the default) a personal phrase rings at
the crossing as Hey Leo does, and a reject clears that ring
(tests/test_hv80_personal_ring.py). The ring assertions here pin the
behaviour before HV-80, which `personal_ring_early` false restores: they run
under the `late_ring` fixture.
"""

import asyncio
import json

import aiohttp
import pytest

import _oww_stub
import _sources

_oww_stub.install()

import em_controller  # noqa: E402 — must follow the stub
import em_multiwake  # noqa: E402
import em_scenes  # noqa: E402
import em_state  # noqa: E402
import em_wakeverify  # noqa: E402

URL = "http://checker.test/wake"
MERMAID = {"model": "hey_princess_mermaid", "threshold": 0.65, "personal": True}
CATALOGUE = ('[{"id": "princess_mermaid", "phrase": "hey princess mermaid", '
             '"person": "caycay", "model": "hey_princess_mermaid", "enabled": true}]')
ACCEPT = {"accept": True, "person_ok": True, "person": "caycay",
          "person_score": 0.8, "person_margin": 0.1, "why": "ok"}


@pytest.fixture(autouse=True, scope="module")
def _drop_the_stub():
    yield
    _oww_stub.uninstall()


class _WS:
    def __init__(self, timeline, device_id):
        self.timeline, self.device_id = timeline, device_id

    async def send(self, raw):
        self.timeline.append((self.device_id, json.loads(raw)))


def _device(timeline, device_id="girls_room"):
    d = em_controller.Device(device_id, "10.0.0.1", ["led_anim"], None)
    d.control_ws = _WS(timeline, device_id)
    d.led_scene = em_scenes.resolve({})
    d.wake_word_enabled = True
    d.muted = False
    d.wake_arb_ms = 700
    d.oww_model = "hey_leo_v6"
    return d


def _ev(model=None, session=7, preroll=b"\x00\x01" * 800, score=0.8, threshold=0.65,
        barge=False):
    return {
        "captured_mono": None, "session": session, "score": score,
        "threshold": threshold, "age_ms": 40, "floor": None, "level": None,
        "peak": None, "barge": barge, "arrived": asyncio.get_event_loop().time(),
        "preroll": preroll, "model": model,
    }


def _kinds(timeline, device_id="girls_room"):
    out = []
    for who, msg in timeline:
        if who == "verify":
            out.append(f"verify:{msg}")
        elif who == "claim":
            out.append(f"claim:{msg}")
        elif who != device_id:
            continue
        elif msg.get("type") == "led_anim" and \
                msg.get("anim") == em_scenes.resolve({})["listening_anim"]:
            out.append("ring")
        elif msg.get("type") == "led_anim":
            out.append(f"anim:{(msg.get('anim') or {}).get('pattern')}")
        elif msg.get("type") in ("listen_ack", "listen_close", "play_cue"):
            out.append(f"{msg['type']}:{msg.get('reason', '')}")
        elif msg.get("type") == "turn":
            out.append("turn")
        elif msg.get("type") == "dropped":
            out.append("no_ha_recorded")
        else:
            out.append(msg.get("type"))
    return out


@pytest.fixture
def env(monkeypatch):
    timeline = []
    state = {"serves": True, "winner": None, "verdict": ACCEPT, "claims": [],
             "turn_wake": []}
    monkeypatch.setattr(em_wakeverify, "_cached", em_wakeverify.Settings(
        url=URL, timeout_s=0.3, on_error="accept", personal_timeout_s=1.5))
    monkeypatch.setattr(em_multiwake, "_catalogue", em_multiwake.parse_catalogue(CATALOGUE))
    monkeypatch.setattr(em_multiwake, "_pushed", {"girls_room": [MERMAID], "kitchen": [MERMAID]})
    monkeypatch.setattr(em_multiwake, "_arbiters", {})
    seen_posts = []

    async def post(url, payload, timeout_s):
        v = state["verdict"]
        seen_posts.append((payload, timeout_s))
        await asyncio.sleep(0.01)
        timeline.append(("verify", "error" if isinstance(v, type) else
                         ("accept" if isinstance(v, dict) and v.get("accept") else "reject")))
        if isinstance(v, type):
            raise v()
        return 200, v

    monkeypatch.setattr(em_wakeverify, "post_json", post)

    async def claim(device, heard_at, level=None, by="controller", over_playback=False,
                    score=None, phrase=""):
        state["claims"].append({"device": device.device_id, "score": score, "phrase": phrase})
        timeline.append(("claim", phrase or "house"))
        return state["winner"] or device.device_id

    async def turn(device, **kw):
        state["turn_wake"].append(dict(device.last_wake or {}))
        timeline.append((device.device_id, {"type": "turn"}))
        await em_controller.leds_listening(device)

    async def dropped(device, label, info):
        timeline.append((device.device_id, {"type": "dropped"}))
        device.last_turn_outcome = "no_ha"

    async def noop(*a, **kw):
        return None

    monkeypatch.setattr(em_controller.esphome, "can_serve_turn", lambda _id: state["serves"])
    monkeypatch.setattr(em_controller.esphome, "record_dropped_wake", dropped)
    monkeypatch.setattr(em_controller.esphome, "abort_ha_run", lambda *a, **k: None)
    monkeypatch.setattr(em_controller.esphome, "cancel_voice_turn", lambda *a, **k: None)
    monkeypatch.setattr(em_controller.esphome, "note_barged", lambda *a, **k: None)
    monkeypatch.setattr(em_controller, "_claim_wake", claim)
    monkeypatch.setattr(em_controller, "_run_voice_locked", turn)
    monkeypatch.setattr(em_controller.em_dbwriter, "submit", lambda *a, **k: None)
    monkeypatch.setattr(em_controller.em_noreply, "play", noop)
    monkeypatch.setattr(em_controller, "NO_HA_HOLD_S", 0.0)
    monkeypatch.setattr(em_state, "devices", {})
    state["posts"] = seen_posts
    return timeline, state


@pytest.fixture
def late_ring(monkeypatch):
    """personal_ring_early false: the HV-63 ring rules, exactly."""
    monkeypatch.setenv("PERSONAL_RING_EARLY", "0")


def _wake(timeline, *pairs):
    async def go():
        em_state.devices["bystander"] = _device([], "bystander")
        for d, _ in pairs:
            em_state.devices[d.device_id] = d
        await asyncio.gather(*(em_controller._private_wake_turn(d, _ev(**ev)) for d, ev in pairs))
    asyncio.run(go())


# ── Accepted ─────────────────────────────────────────────────────────────────

def test_an_accepted_personal_wake_acks_after_the_check_then_rings(env, late_ring):
    timeline, state = env
    d = _device(timeline)
    _wake(timeline, (d, {"model": "hey_princess_mermaid"}))
    kinds = _kinds(timeline)
    assert kinds[:6] == ["claim:hey princess mermaid", "verify:accept",
                         "listen_ack:", "beam_lock", "turn", "ring"]
    assert not any(k == "ring" or k.startswith("anim:") for k in kinds[:kinds.index("turn")]), \
        "no ring before the turn: the Echo drew none, and nothing else may"
    payload, timeout_s = state["posts"][0]
    assert (payload["model"], payload["phrase"], payload["personal"]) == \
        ("hey_princess_mermaid", "hey princess mermaid", "1")
    # HV-80 A3: the request's timeout is what is left of 1.5s since the wake.
    assert 0.5 < timeout_s <= 1.5
    # The turn records the model that FIRED, not the device's Hey Leo.
    assert state["turn_wake"][0]["model"] == "hey_princess_mermaid"
    assert state["turn_wake"][0]["phrase"] == "hey princess mermaid"


def test_a_personal_claim_is_its_own_phrase_scored_against_its_own_bar(env):
    timeline, state = env
    _wake(timeline, (_device(timeline), {"model": "hey_princess_mermaid", "score": 0.78}))
    (c,) = state["claims"]
    assert c["phrase"] == "hey princess mermaid"
    assert c["score"] == pytest.approx(0.78 / 0.65)


# ── Rejected: silent, for every reason ───────────────────────────────────────

SILENT = ["listen_close:rejected"]


@pytest.mark.parametrize("verdict", [
    {"accept": False, "person_ok": False, "why": "not_caycay"},
    {"accept": True},                       # accept without person_ok
    {"accept": True, "person_ok": False},
    asyncio.TimeoutError, aiohttp.ClientError,
    {"nonsense": 1},
])
def test_a_rejected_personal_wake_shows_and_plays_nothing(env, late_ring, verdict):
    timeline, state = env
    state["verdict"] = verdict
    d = _device(timeline)
    _wake(timeline, (d, {"model": "hey_princess_mermaid"}))
    sent = [k for k in _kinds(timeline) if not k.startswith(("verify", "claim"))]
    assert sent == SILENT
    assert d.last_wake is None


def test_no_checker_configured_rejects_a_personal_wake(env, late_ring, monkeypatch):
    timeline, state = env
    monkeypatch.setattr(em_wakeverify, "_cached", em_wakeverify.Settings(url=""))
    _wake(timeline, (_device(timeline), {"model": "hey_princess_mermaid"}))
    assert [k for k in _kinds(timeline) if not k.startswith("claim")] == SILENT
    assert state["posts"] == []


def test_a_personal_wake_with_no_clip_is_rejected(env, late_ring):
    timeline, state = env
    _wake(timeline, (_device(timeline), {"model": "hey_princess_mermaid", "preroll": None}))
    assert [k for k in _kinds(timeline) if not k.startswith("claim")] == SILENT
    assert state["posts"] == []


def test_a_rejected_personal_wake_with_no_ha_shows_no_cue_either(env, late_ring):
    timeline, state = env
    state["serves"] = False
    state["verdict"] = {"accept": False}
    _wake(timeline, (_device(timeline), {"model": "hey_princess_mermaid"}))
    assert [k for k in _kinds(timeline) if not k.startswith("verify")] == SILENT


def test_an_accepted_personal_wake_with_no_ha_lights_then_stands_down(env, late_ring):
    timeline, state = env
    state["serves"] = False
    _wake(timeline, (_device(timeline), {"model": "hey_princess_mermaid"}))
    kinds = _kinds(timeline)
    assert kinds[:2] == ["verify:accept", "listen_close:no_ha"]
    assert kinds.index("ring") < kinds.index("no_ha_recorded"), \
        "the Echo drew no ring, so the stand-down lights it before the cue"


def test_a_personal_wake_that_cedes_clears_nothing(env, late_ring):
    timeline, state = env
    state["winner"] = "kitchen"
    _wake(timeline, (_device(timeline), {"model": "hey_princess_mermaid"}))
    sent = [k for k in _kinds(timeline) if not k.startswith(("verify", "claim"))]
    assert sent == ["listen_close:ceded"], "a leds_off would blank whatever the ring shows"


def test_a_model_the_echo_was_not_told_to_score_is_closed(env, monkeypatch):
    timeline, state = env
    monkeypatch.setattr(em_multiwake, "_pushed", {})
    _wake(timeline, (_device(timeline), {"model": "hey_princess_mermaid"}))
    assert _kinds(timeline) == ["listen_close:unknown_model"]
    assert state["posts"] == [] and state["claims"] == []


# ── Hey Leo is unchanged beside it ───────────────────────────────────────────

def test_hey_leo_takes_the_path_it_always_did(env):
    timeline, state = env
    state["verdict"] = {"accept": True}
    d = _device(timeline, "kitchen")
    _wake(timeline, (d, {"model": None, "score": 0.9, "threshold": 0.5}))
    kinds = _kinds(timeline, "kitchen")
    assert kinds[:5] == ["claim:house", "verify:accept", "listen_ack:", "beam_lock", "turn"]
    (c,) = state["claims"]
    assert c["phrase"] == "" and c["score"] == 0.9, "raw score, the fleet arbiter"
    payload, timeout_s = state["posts"][0]
    assert payload["personal"] == "0" and payload["phrase"] == "" and timeout_s == 0.3
    assert state["turn_wake"][0] == {"model": "hey_leo_v6", "score": 0.9,
                                     "threshold": 0.5, "noise_floor": 0.0}


def test_hey_leo_still_accepts_when_the_checker_times_out(env):
    timeline, state = env
    state["verdict"] = asyncio.TimeoutError
    _wake(timeline, (_device(timeline, "kitchen"), {"model": "hey_leo_v6", "score": 0.9,
                                                    "threshold": 0.5}))
    assert "listen_ack:" in _kinds(timeline, "kitchen")


def test_hey_leo_rejected_still_clears_the_ring_the_echo_drew(env):
    timeline, state = env
    state["verdict"] = {"accept": False}
    _wake(timeline, (_device(timeline, "kitchen"), {"score": 0.9, "threshold": 0.5}))
    assert _kinds(timeline, "kitchen")[-2:] == ["listen_close:rejected", "anim:off"]


def test_hey_leo_in_one_room_and_a_personal_phrase_in_another_both_answer(env, monkeypatch):
    timeline, state = env
    kitchen, girls = _device(timeline, "kitchen"), _device(timeline, "girls_room")

    async def post(url, payload, timeout_s):
        await asyncio.sleep(0.01)
        return 200, ACCEPT if payload["personal"] == "1" else {"accept": True}
    monkeypatch.setattr(em_wakeverify, "post_json", post)
    _wake(timeline, (kitchen, {"score": 0.9, "threshold": 0.5}),
          (girls, {"model": "hey_princess_mermaid"}))
    assert "turn" in _kinds(timeline, "kitchen")
    assert "turn" in _kinds(timeline, "girls_room")
    assert {c["phrase"] for c in state["claims"]} == {"", "hey princess mermaid"}


# ── Never a barge, never without a session ───────────────────────────────────

def test_a_personal_wake_during_a_turn_is_declined_not_a_barge(env):
    timeline, state = env
    d = _device(timeline)
    d.barge_in_enabled = True
    d.thinking = True

    async def go():
        await em_controller._private_barge(d, _ev(model="hey_princess_mermaid"))
    asyncio.run(go())
    assert _kinds(timeline) == ["listen_close:busy"]
    assert d.barge_detected is False


def test_hey_leo_during_a_turn_still_barges(env):
    timeline, state = env
    d = _device(timeline)
    d.barge_in_enabled = True
    d.thinking = True

    async def go():
        em_state.devices["girls_room"] = d
        await em_controller._private_barge(d, _ev(model=None, score=0.3, threshold=0.25))
    asyncio.run(go())
    assert d.barge_detected is True
    assert "listen_ack:" in _kinds(timeline)


def test_an_extra_wake_with_no_session_is_ignored(env, monkeypatch):
    timeline, state = env
    d = _device(timeline)
    offered = []
    monkeypatch.setattr(d.pending_wake, "offer", lambda *a, **k: offered.append(a) or True)
    d.oww_on_device = "on"

    async def go():
        await em_controller._on_oww_wake(d, {"type": "oww_wake", "score": 0.8,
                                             "threshold": 0.65, "ageMs": 10,
                                             "model": "hey_princess_mermaid"})
        await em_controller._on_oww_wake(d, {"type": "oww_wake", "score": 0.8,
                                             "threshold": 0.5, "ageMs": 10})
    asyncio.run(go())
    assert len(offered) == 1, "only the primary's wake may start a streamed turn"


# ── Home Assistant gets the phrase that fired ────────────────────────────────

def test_the_voice_turn_sends_ha_the_phrase_that_fired():
    src = next(p for p in _sources.MODULES if p.name == "em_esphome.py").read_text()
    i = src.index("wake_word_phrase = (")
    assert "em_multiwake.ha_phrase(wake_info, satellite.oww_model_info.name)" in src[i:i + 400]


# ── A ringing alarm is held only once the phrase is accepted ─────────────────

@pytest.mark.parametrize("verdict,held", [(ACCEPT, True), ({"accept": False}, False)])
def test_a_personal_wake_holds_a_ringing_alarm_only_once_accepted(env, monkeypatch, verdict, held):
    timeline, state = env
    state["verdict"] = verdict
    monkeypatch.setattr(em_controller, "_ringing_devices", lambda: ["kitchen"])

    async def hold():
        timeline.append(("girls_room", {"type": "alarm_hold"}))
    monkeypatch.setattr(em_controller, "_hold_alarms", hold)
    _wake(timeline, (_device(timeline), {"model": "hey_princess_mermaid"}))
    kinds = _kinds(timeline)
    assert ("alarm_hold" in kinds) is held
    if held:
        assert kinds.index("verify:accept") < kinds.index("alarm_hold") < kinds.index("listen_ack:")


def test_hey_leo_still_holds_a_ringing_alarm_at_once(env, monkeypatch):
    timeline, state = env
    state["verdict"] = {"accept": True}
    monkeypatch.setattr(em_controller, "_ringing_devices", lambda: ["kitchen"])

    async def hold():
        timeline.append(("kitchen", {"type": "alarm_hold"}))
    monkeypatch.setattr(em_controller, "_hold_alarms", hold)
    _wake(timeline, (_device(timeline, "kitchen"), {"score": 0.9, "threshold": 0.5}))
    kinds = _kinds(timeline, "kitchen")
    assert kinds.index("alarm_hold") < kinds.index("listen_ack:")
    assert kinds.count("alarm_hold") == 1
