"""
HV-80 A2-A4: a personal wake phrase runs Hey Leo's pipeline.

Driven for real through `_private_wake_turn` with the fakes of
tests/test_personal_wake_turn.py (checker, arbitration, turn), recording
every control message:

- A2: the ring lights at the crossing, before the check; the wake sound stays
  on listen_ack, which the Echo plays as it does for Hey Leo. A reject, a
  cede, a no-HA stand-down and the no-HA unvouched close all clear that ring
  with no sound and no turn. `personal_ring_early` false is the HV-63 path.
- A3: the check gets the pre-roll plus up to 500 ms after the crossing, with
  `post_ms` and `budget_ms`, and the deadline holds when no frames come.
- A4: one row per personal wake; none for Hey Leo.
- Hey Leo: a primary wake's held frames reach voice_queue byte for byte.

Every test here is keyed on the `personal` flag; two different personal
phrases (hey_grok, hey_princess_mermaid) are run through the same tests.
"""

import asyncio
import base64
import json

import pytest

import _oww_stub
from test_personal_wake_turn import (  # noqa: F401 — fixtures used by name
    _device, _drop_the_stub, _ev, _kinds, _wake, env, late_ring,
)
import test_hv80_personal_tail as tail

_oww_stub.install()

import em_controller  # noqa: E402
import em_listen  # noqa: E402
import em_multiwake  # noqa: E402
import em_wakeverify  # noqa: E402

GROK = {"model": "hey_grok", "threshold": 0.95, "personal": True}
MERMAID = {"model": "hey_princess_mermaid", "threshold": 0.65, "personal": True}
CATALOGUE = json.dumps([
    {"id": "hey_grok", "phrase": "hey grok", "person": "dad", "model": "hey_grok",
     "enabled": True},
    {"id": "princess_mermaid", "phrase": "hey princess mermaid", "person": "caycay",
     "model": "hey_princess_mermaid", "enabled": True},
])
PHRASES = ["hey_grok", "hey_princess_mermaid"]


@pytest.fixture
def both(env, monkeypatch, tmp_path):
    """Both personal phrases pushed to every Echo; the row log in tmp."""
    monkeypatch.setattr(em_multiwake, "_catalogue", em_multiwake.parse_catalogue(CATALOGUE))
    monkeypatch.setattr(em_multiwake, "_pushed", {"girls_room": [GROK, MERMAID],
                                                  "kitchen": [GROK, MERMAID]})
    monkeypatch.delenv("PERSONAL_RING_EARLY", raising=False)
    monkeypatch.delenv("PERSONAL_TAIL_MAX_MS", raising=False)
    log_path = tmp_path / "personal-wake.jsonl"
    monkeypatch.setenv(em_multiwake.ENV_LOG, str(log_path))
    timeline, state = env
    state["rows"] = log_path
    return timeline, state


def _rows(state):
    p = state["rows"]
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


def _sent(kinds):
    return [k for k in kinds if not k.startswith(("verify", "claim"))]


# ── A2: the ring at the crossing, the sound on the ack ───────────────────────

@pytest.mark.parametrize("model", PHRASES)
def test_a_personal_wake_rings_before_the_check_and_plays_no_cue_before_the_ack(both, model):
    timeline, state = both
    _wake(timeline, (_device(timeline), {"model": model}))
    kinds = _kinds(timeline)
    assert kinds[0] == "ring", kinds
    assert kinds.index("ring") < kinds.index("verify:accept") < kinds.index("listen_ack:")
    assert not any(k.startswith("play_cue") for k in kinds[:kinds.index("listen_ack:")])
    assert "turn" in kinds


@pytest.mark.parametrize("model", PHRASES)
def test_accept_acks_and_leaves_the_wake_sound_to_the_echo(both, model):
    timeline, state = both
    _wake(timeline, (_device(timeline), {"model": model}))
    kinds = _kinds(timeline)
    assert kinds.count("listen_ack:") == 1
    assert not any(k.startswith("play_cue") for k in kinds), "fw plays it on listen_ack"


@pytest.mark.parametrize("model", PHRASES)
@pytest.mark.parametrize("verdict", [
    {"accept": False, "person_ok": False, "why": "not_dad"},
    {"accept": True, "person_ok": False},
    asyncio.TimeoutError,
])
def test_reject_clears_the_ring_silently(both, model, verdict):
    timeline, state = both
    state["verdict"] = verdict
    d = _device(timeline)
    _wake(timeline, (d, {"model": model}))
    assert _sent(_kinds(timeline)) == ["ring", "listen_close:rejected", "anim:off"]
    assert d.last_wake is None


def test_a_cede_clears_the_early_ring(both):
    timeline, state = both
    state["winner"] = "kitchen"
    _wake(timeline, (_device(timeline), {"model": "hey_grok"}))
    assert _sent(_kinds(timeline)) == ["ring", "listen_close:ceded", "anim:off"]


def test_no_ha_accept_rings_once_then_stands_down(both):
    timeline, state = both
    state["serves"] = False
    _wake(timeline, (_device(timeline), {"model": "hey_grok"}))
    kinds = _kinds(timeline)
    assert kinds.count("ring") == 1
    assert kinds.index("ring") < kinds.index("listen_close:no_ha") < kinds.index("no_ha_recorded")
    assert "listen_ack:" not in kinds and "turn" not in kinds


def test_no_ha_unvouched_close_clears_the_early_ring(both):
    timeline, state = both
    state["serves"] = False
    state["verdict"] = {"accept": False}
    _wake(timeline, (_device(timeline), {"model": "hey_princess_mermaid"}))
    assert _sent(_kinds(timeline)) == ["ring", "listen_close:rejected", "anim:off"]


def test_ring_early_false_is_the_hv63_path(both, late_ring):
    timeline, state = both
    _wake(timeline, (_device(timeline), {"model": "hey_grok"}))
    kinds = _kinds(timeline)
    assert kinds[:4] == ["claim:hey grok", "verify:accept", "listen_ack:", "beam_lock"]
    state["verdict"] = {"accept": False}
    timeline.clear()
    _wake(timeline, (_device(timeline), {"model": "hey_grok"}))
    assert _sent(_kinds(timeline)) == ["listen_close:rejected"]


def test_ring_early_option():
    assert em_multiwake.ring_early({}) is True
    assert em_multiwake.ring_early({"PERSONAL_RING_EARLY": "1"}) is True
    for off in ("0", "false", "off", "no"):
        assert em_multiwake.ring_early({"PERSONAL_RING_EARLY": off}) is False


def test_hey_leo_is_untouched_by_the_ring_option(both):
    timeline, state = both
    state["verdict"] = {"accept": True}
    _wake(timeline, (_device(timeline, "kitchen"), {"score": 0.9, "threshold": 0.5}))
    kinds = _kinds(timeline, "kitchen")
    assert kinds[:5] == ["claim:house", "verify:accept", "listen_ack:", "beam_lock", "turn"]
    payload, _ = state["posts"][0]
    assert "post_ms" not in payload and "budget_ms" not in payload
    assert _rows(state) == [], "Hey Leo writes no row"


# ── A3: the check hears past the crossing, inside its budget ─────────────────

def _wav_ms(payload):
    wav = base64.b64decode(payload["audio_wav_b64"])
    return (len(wav) - 44) // 2 * 1000 // 16000


def _held(d, session, frames):
    for f in frames:
        d.listen_router.frame(session, f, asyncio.get_event_loop().time())


def test_the_check_gets_the_preroll_plus_500ms_after_the_crossing(both):
    timeline, state = both
    x, _ = tail._a_session()
    d = _device(timeline)
    preroll = b"\x00\x01" * 800                 # 50 ms

    async def go():
        from em_state import devices
        devices["girls_room"] = d
        _held(d, 7, tail._frames(x))
        await em_controller._private_wake_turn(d, _ev(model="hey_grok", preroll=preroll))
    asyncio.run(go())
    payload, timeout_s = state["posts"][0]
    assert payload["post_ms"] == 500
    assert _wav_ms(payload) == 50 + 500
    assert 0 < payload["budget_ms"] <= 1500
    assert timeout_s == pytest.approx(payload["budget_ms"] / 1000)
    pcm = base64.b64decode(payload["audio_wav_b64"])[44:]
    assert pcm[len(preroll):] == x.tobytes()[4 * 2560: 4 * 2560 + 16000], \
        "post-crossing audio starts after the 4 lead frames"


def test_the_deadline_holds_when_no_frames_come(both):
    timeline, state = both
    t0 = []

    async def go():
        t0.append(asyncio.get_event_loop().time())
        await em_controller._private_wake_turn(_device(timeline), _ev(model="hey_grok"))
        t0.append(asyncio.get_event_loop().time())
    asyncio.run(go())
    payload, timeout_s = state["posts"][0]
    assert payload["post_ms"] == 0
    assert payload["budget_ms"] <= 1500 - 400, "the 460 ms wait came out of the budget"
    assert t0[1] - t0[0] < 1.0


def test_the_wait_ends_when_the_session_closes():
    async def go():
        r = em_listen.SessionRouter()
        r.frame(2, bytes(2560), 0.0)
        r.close(2)
        t = asyncio.get_event_loop().time()
        pcm = await em_multiwake.post_crossing_audio(r, 2, 5.0)
        return pcm, asyncio.get_event_loop().time() - t
    pcm, took = asyncio.run(go())
    assert pcm == b"" and took < 0.1


def test_post_crossing_pcm_skips_three_frames_when_the_lead_is_unknown():
    frames = [b"\x01\x00" * 1280, b"\x02\x00" * 1280, b"\x03\x00" * 1280, b"\x04\x00" * 1280]
    assert em_listen.post_crossing_pcm(frames)[:2] == b"\x04\x00"
    assert em_listen.post_crossing_pcm([]) == b""


def test_a_spent_budget_rejects_without_posting():
    seen = []

    async def post(url, payload, timeout_s):
        seen.append(payload)
        return 200, {"accept": True, "person_ok": True}

    async def go():
        cfg = em_wakeverify.Settings(url="http://x/wake", personal_timeout_s=0.3)
        t0 = asyncio.get_event_loop().time() - 1.0
        return await em_wakeverify.check(cfg, device_id="d", score=0.9, rms=0.1,
                                         pcm=b"\x00\x01" * 10, post=post, personal=True,
                                         t0=t0)
    assert asyncio.run(go()) is False
    assert seen == []


def test_a_failing_collector_still_posts_the_preroll():
    seen = []

    async def post(url, payload, timeout_s):
        seen.append(payload)
        return 200, {"accept": True, "person_ok": True}

    async def broken():
        raise RuntimeError("router gone")

    async def go():
        cfg = em_wakeverify.Settings(url="http://x/wake", personal_timeout_s=1.5)
        return await em_wakeverify.check(cfg, device_id="d", score=0.9, rms=0.1,
                                         pcm=b"\x00\x01" * 10, post=post, personal=True,
                                         post_audio=broken,
                                         t0=asyncio.get_event_loop().time())
    assert asyncio.run(go()) is True
    assert seen[0]["post_ms"] == 0


# ── A4: one row per personal wake ────────────────────────────────────────────

ROW_KEYS = {"ts", "kind", "device", "room", "id", "model", "phrase", "score",
            "lead_ms_dropped", "tail_ms_dropped", "cut", "post_ms", "verify_ms",
            "ack_ms", "ring", "decision", "why"}


def test_an_accepted_wake_writes_one_row_with_the_trim(both, monkeypatch):
    timeline, state = both
    x, _ = tail._a_session()
    d = _device(timeline)

    async def turn(device, session=None, **kw):
        # What the real turn does first: open the router, held frames out.
        device.listen_router.open(session, asyncio.get_event_loop().time())

    monkeypatch.setattr(em_controller, "_run_voice_locked", turn)

    async def go():
        from em_state import devices
        devices["girls_room"] = d
        _held(d, 7, tail._frames(x))
        ev = _ev(model="hey_grok")
        ev["floor"] = 10 ** (tail.FLOOR_DBFS / 20.0)   # the Echo's floor rides the wake
        await em_controller._private_wake_turn(d, ev)
    asyncio.run(go())
    (row,) = _rows(state)
    assert set(row) == ROW_KEYS
    assert (row["kind"], row["id"], row["model"], row["phrase"]) == \
        ("personal_wake", "hey_grok", "hey_grok", "hey grok")
    assert (row["decision"], row["ring"], row["cut"]) == ("accept", "early", "quiet")
    assert (row["lead_ms_dropped"], row["tail_ms_dropped"], row["post_ms"]) == (320, 300, 500)
    assert isinstance(row["verify_ms"], int) and isinstance(row["ack_ms"], int)
    assert row["ack_ms"] >= row["verify_ms"]
    text = state["rows"].read_text()
    assert "10.0.0.1" not in text and "audio" not in text


@pytest.mark.parametrize("verdict,winner,serves,decision", [
    ({"accept": False, "why": "not_dad"}, None, True, "reject"),
    (None, "kitchen", True, "ceded"),
    (None, None, False, "no_ha"),
])
def test_every_decision_writes_one_row(both, verdict, winner, serves, decision):
    timeline, state = both
    if verdict is not None:
        state["verdict"] = verdict
    state["winner"], state["serves"] = winner, serves
    _wake(timeline, (_device(timeline), {"model": "hey_princess_mermaid"}))
    (row,) = _rows(state)
    assert row["decision"] == decision and row["id"] == "princess_mermaid"


def test_a_stale_personal_wake_writes_a_row(both):
    timeline, state = both
    d = _device(timeline)

    async def go():
        ev = _ev(model="hey_grok")
        ev["age_ms"] = 60_000
        await em_controller._private_wake_turn(d, ev)
    asyncio.run(go())
    (row,) = _rows(state)
    assert row["decision"] == "stale"


def test_no_row_when_the_log_directory_is_absent(tmp_path):
    em_multiwake.append_row({"kind": "personal_wake"}, str(tmp_path / "nope" / "x.jsonl"))
    assert not (tmp_path / "nope").exists()
    em_multiwake.append_row({"kind": "personal_wake"}, "")


# ── Hey Leo: the held frames reach the turn byte for byte ────────────────────

class _Stop(Exception):
    pass


@pytest.mark.parametrize("personal", [False, True])
def test_held_frames_through_run_voice_locked(personal, monkeypatch):
    monkeypatch.delenv("PERSONAL_TAIL_MAX_MS", raising=False)
    x, _ = tail._a_session()
    frames = tail._frames(x)
    d = _device([], "kitchen")
    d.noise_floor = 10 ** (tail.FLOOR_DBFS / 20.0)

    async def stop(*a, **k):
        raise _Stop()   # after the router opened: the rest is the HA turn
    monkeypatch.setattr(em_controller.em_player, "interrupt", stop)

    async def go():
        _held(d, 11, frames)
        wake = em_multiwake.Wake(model="hey_grok", primary=False, personal=True,
                                 phrase="hey grok", threshold=0.95) if personal \
            else em_multiwake.PRIMARY_UNKNOWN
        em_multiwake.arm_tail_trim(d, 11, wake)
        with pytest.raises(_Stop):
            await em_controller._run_voice_locked(d, trigger_label="t", is_wakeword=True,
                                                  session=11)
        out = []
        while not d.voice_queue.empty():
            out.append(d.voice_queue.get_nowait())
        return out
    out = asyncio.run(go())
    if personal:
        assert out and out != frames and all(len(f) == 2560 for f in out)
    else:
        assert out == frames, "Hey Leo: every held frame, byte for byte"
