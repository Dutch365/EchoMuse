"""HV-495: a far Dot's late copy of one "Hey Leo" does not get its own turn.

tests/data/hv495_contests.jsonl is the live arbitration log of 2027-01-01,
verbatim but for `at`, the local time each group is known by. hv495_replay
feeds its claims to the real WakeArbiter at their logged arrival times, on a
virtual clock. The turn that gets stopped is driven through em_latewake and
the real satellite.
"""

import asyncio
import types
from pathlib import Path

import pytest

import _oww_stub

_oww_stub.install()
try:
    import em_controller
finally:
    _oww_stub.uninstall()

import em_arbiter  # noqa: E402
import em_esphome  # noqa: E402
import em_latewake  # noqa: E402
import em_noreply  # noqa: E402
import em_start  # noqa: E402
import em_state  # noqa: E402
import hv495_replay as replay  # noqa: E402
import test_personal_wake_turn as private  # noqa: E402
from test_personal_wake_turn import _device, _ev, _kinds  # noqa: E402
from test_run_end_after_stt import ET, satellite, send  # noqa: E402

env = private.env  # the fixture
DATA = Path(__file__).parent / "data" / "hv495_contests.jsonl"
BOYS, KITCHEN, LIVING, GIRLS, MASTER = (
    "G090LF09646219E5", "G090LF11747306JA", "G090LF1073051TKD",
    "G090LF09649200P3", "G090LF1072941E3F")


def contest(at):
    rows = [r for r in replay.load(DATA) if r["at"] == at]
    assert rows, at
    return rows


def claim(serial, arrived, level, snr, lag=0.1, score=0.9, **kw):
    return {"claims": [{
        "serial": serial, "score": score, "level": level, "peak": level,
        "floor": None if snr is None else level - snr, "snr": snr,
        "heard_at": arrived - lag, "arrival_lag_s": lag,
        "over_playback": False, "suspect_echo": False, **kw}],
        "window": {"hold_s": 0.35, "min_wait_s": 0.15, "cap_s": 0.6}}


def reasons(log):
    return [(r["claims"][-1]["serial"], r["reason"]) for r in log]


# ── The day's contests ───────────────────────────────────────────────────────

@pytest.mark.parametrize("at, before, after, quiet", [
    ("15:54:22", {KITCHEN, LIVING}, {KITCHEN}, {LIVING}),
    ("15:55:39", {LIVING, GIRLS}, {LIVING}, {GIRLS}),
    ("15:56:30", {LIVING, MASTER}, {LIVING}, {MASTER, GIRLS}),
    ("15:56:50", {LIVING, MASTER}, {LIVING}, {MASTER}),
    ("17:05:48", {LIVING, KITCHEN}, {LIVING}, {KITCHEN}),
])
def test_a_late_weaker_or_similar_copy_stays_quiet(at, before, after, quiet):
    rows = contest(at)
    assert set(replay.simulate(rows, 0.0)[0]) == before, "what happened that day"
    started, log = replay.simulate(rows)
    assert set(started) == after
    assert {s for s, why in reasons(log) if why == "late_far_copy"} == quiet
    late = next(r for r in log if r["reason"] == "late_far_copy")
    assert late["winner"] in after and late["against"]["serial"] in after
    assert late["since_grant_s"] <= replay.SAME_S


def test_1635_kitchen_takes_the_turn_from_the_girls_room():
    rows = contest("16:35:42")
    assert set(replay.simulate(rows, 0.0)[0]) == {GIRLS, KITCHEN, LIVING, MASTER}
    stopped = []
    started, log = replay.simulate(
        rows, revoke=lambda loser, to: stopped.append((loser, to)) or "pipeline")
    assert stopped == [(GIRLS, KITCHEN)]
    assert KITCHEN in started and GIRLS not in started and LIVING not in started
    record = next(r for r in log if r["reason"] == "late_takeover")
    assert record["winner"] == KITCHEN and record["replaced"] == GIRLS
    assert record["stopped"] == "pipeline" and record["takeover_basis"] == "snr"
    # Living Room came 1.33 s after Kitchen took the turn.
    assert (LIVING, "late_far_copy") in reasons(log)
    # Master Bedroom came 2.3 s after: outside the window, still its own.
    assert MASTER in started


@pytest.mark.parametrize("at, loser, winner", [
    ("14:01:51", GIRLS, LIVING), ("14:26:44", MASTER, KITCHEN),
    ("17:05:58", GIRLS, LIVING),
])
def test_takeovers_before_the_grant_is_told_are_unchanged(at, loser, winner):
    rows = contest(at)
    off, on = _untimed(replay.simulate(rows, 0.0)), _untimed(replay.simulate(rows))
    assert off == on
    assert on[0] == [winner]
    assert reasons(on[1]) == [(loser, "only"), (winner, "takeover")]


@pytest.mark.parametrize("snr", [14.0, 1.0])
def test_one_dot_alone_is_decided_at_the_same_instant(snr):
    rows = [claim(LIVING, 10.0, -50.0, snr)]
    off, on = _untimed(replay.simulate(rows, 0.0)), _untimed(replay.simulate(rows))
    assert off == on  # decided_at included
    assert on[0] == [LIVING]


def _untimed(result):
    return result[0], [{k: v for k, v in r.items() if k != "wall_time"} for r in result[1]]


# ── The rule's edges ─────────────────────────────────────────────────────────

def test_a_copy_heard_outside_the_window_joins_an_open_contest():
    # Living's claim is too quiet to leave early, so its contest stays open;
    # the Kitchen's copy says it heard 0.45 s earlier, past the 0.3 s window.
    rows = [claim(LIVING, 10.0, -60.0, 1.0, lag=0.05),
            claim(KITCHEN, 10.1, -50.0, 14.0, lag=0.6)]
    assert len(replay.simulate(rows, 0.0)[0]) == 2
    started, log = replay.simulate(rows)
    assert started == [KITCHEN]
    assert len(log) == 1 and len(log[0]["claims"]) == 2, "one ranked contest"


@pytest.mark.parametrize("after_s, turns", [(1.4, 1), (1.6, 2)])
def test_the_window_ends_after_the_grant(after_s, turns):
    # A confident lone claim is granted 150 ms after it was heard.
    rows = [claim(LIVING, 10.0, -50.0, 14.0, lag=0.1),
            claim(GIRLS, 10.05 + after_s, -75.0, 4.0)]
    assert len(replay.simulate(rows)[0]) == turns


def test_losers_do_not_extend_the_window():
    rows = [claim(LIVING, 10.0, -50.0, 14.0), claim(GIRLS, 11.3, -75.0, 4.0),
            claim(MASTER, 12.0, -75.0, 4.0)]
    assert replay.simulate(rows)[0] == sorted([LIVING, MASTER])


def test_the_same_dot_waking_again_is_a_new_wake():
    rows = [claim(LIVING, 10.0, -50.0, 14.0), claim(LIVING, 11.0, -70.0, 5.0)]
    assert replay.simulate(rows, 0.0)[0] == replay.simulate(rows)[0] == [LIVING, LIVING]


@pytest.mark.parametrize("barger", [0, 1])
def test_barge_ins_are_outside_the_rule_on_both_sides(barger):
    rows = [claim(LIVING, 10.0, -50.0, 14.0), claim(GIRLS, 11.0, -75.0, 4.0)]
    rows[barger]["claims"][0]["barge_score"] = 0.6
    assert replay.simulate(rows)[0] == replay.simulate(rows, 0.0)[0] == sorted([LIVING, GIRLS])


def test_a_louder_dot_gets_its_own_turn_once_the_reply_has_begun():
    rows = contest("16:35:42")[:2]
    started, log = replay.simulate(rows, revoke=lambda loser, to: "")
    assert started == sorted([GIRLS, KITCHEN])
    assert [why for _, why in reasons(log)] == ["only", "late_reply_started", "only"]


def _basis(fresh, granted, others=()):
    return em_arbiter.late_takeover_basis(fresh, granted, list(others), {}, 6.0, 6.0)


def test_only_a_clear_level_or_snr_lead_stops_a_running_turn():
    C = em_arbiter.Claim
    granted = C(0.0, "a", -60.0, score=0.7, floor_db=-65.0)
    assert _basis(C(0.0, "b", -54.0, score=0.9, floor_db=-60.0), granted) == "level"
    assert _basis(C(0.0, "b", -58.0, score=0.9, floor_db=-69.0), granted) == "snr"
    assert _basis(C(0.0, "b", -54.5, score=0.9, floor_db=-60.0), granted) is None
    # A score lead decides an untold grant, never a running turn.
    tie = C(0.0, "b", -60.0, score=0.99, floor_db=-65.0)
    assert em_arbiter.takeover_basis(tie, granted, {}, 6.0) == "score"
    assert _basis(tie, granted) is None
    # A quieter room does not outrank the Dot that heard the speech louder.
    assert _basis(C(0.0, "b", -61.0, floor_db=-80.0), granted) is None
    # Nothing comparable, its own playback, or Leo's voice: no lead.
    assert _basis(C(0.0, "b", None), granted) is None
    assert _basis(C(0.0, "b", -40.0, gains=(1,)), granted._replace(gains=(2,))) is None
    near = C(0.0, "b", -50.0, floor_db=-65.0)
    assert _basis(near, granted) == "snr"
    assert _basis(near._replace(over_playback=True), granted) is None
    assert _basis(near._replace(leo_self=True), granted) is None
    # A third Dot already heard it clearly louder than this copy.
    assert _basis(near, granted, [C(0.0, "c", -40.0, floor_db=-60.0)]) is None


def test_only_nearest_mode_and_zero_is_off():
    async def second(mode, same_s):
        arb = em_arbiter.WakeArbiter()
        kw = dict(hold_s=0.01, mode=mode, same_utterance_s=same_s, log_path="",
                  takeover_max_s=0, level=-50.0, floor_db=-60.0)
        now = asyncio.get_running_loop().time
        await arb.contest("a", 0.001, heard_at=now() - 0.5, **kw)
        return await arb.contest("b", 0.001, heard_at=now(), **kw)
    assert asyncio.run(second("nearest", 1.5)) == "a"
    for mode, same_s in (("nearest", 0.0), ("legacy", 1.5), ("shadow", 1.5)):
        assert asyncio.run(second(mode, same_s)) == "b"


def test_a_released_winner_holds_nothing():
    """The wake check refused the winner, so the next Dot may still answer."""
    async def go():
        arb = em_arbiter.WakeArbiter()
        kw = dict(hold_s=0.01, mode="nearest", same_utterance_s=1.5, log_path="",
                  takeover_max_s=0, floor_db=-80.0)
        await arb.contest("a", 0.3, level=-50.0, **kw)
        arb.release("a")
        return await arb.contest("b", 0.3, level=-70.0, **kw)
    assert asyncio.run(go()) == "b"


# ── Stopping the quieter Dot's turn ──────────────────────────────────────────

@pytest.fixture
def girls(monkeypatch):
    """The Girls Room mid-turn: HA is listening and nothing has been said."""
    s = satellite()
    sent = []
    s._transport = types.SimpleNamespace(is_closing=lambda: False)
    s._send_one = sent.append
    s._trace = types.SimpleNamespace(
        trigger="wakeword-dev(0.990)", stt_text="", t_stt_ms=-1, t_tts_url_ms=-1,
        elapsed_ms=lambda: 1)
    send(s, ET.VOICE_ASSISTANT_RUN_START)
    send(s, ET.VOICE_ASSISTANT_STT_START)
    device = types.SimpleNamespace(
        device_id=GIRLS, speaking=False, cancel_event=asyncio.Event())
    monkeypatch.setattr(em_state, "devices", {GIRLS: device})
    monkeypatch.setattr(em_esphome, "get_server", lambda _id: types.SimpleNamespace(
        get_satellite=lambda: s))
    return types.SimpleNamespace(device=device, satellite=s, sent=sent)


def test_a_running_turn_is_cancelled_and_has_pipeline_aborted(girls):
    assert em_latewake.revoke(GIRLS, KITCHEN) == "pipeline"
    assert girls.device.cancel_event.is_set()
    assert girls.satellite._turn_cancelled
    assert girls.satellite._turn_end_reason == "ceded"
    assert girls.satellite._tts_event.is_set()
    assert [m.start for m in girls.sent] == [False], "one abort to Home Assistant"
    assert not getattr(girls.device, "wake_ceded_to", ""), "nothing left to stand down"
    assert em_noreply.reason_code("ceded", "yes") == "", "it is not a failed turn"


@pytest.mark.parametrize("begun", ["intent", "tts", "speaking", "button"])
def test_a_reply_or_a_button_turn_is_left_alone(girls, begun):
    if begun == "intent":
        send(girls.satellite, ET.VOICE_ASSISTANT_INTENT_END)
    elif begun == "tts":
        send(girls.satellite, ET.VOICE_ASSISTANT_TTS_START)
    elif begun == "speaking":
        girls.device.speaking = True
    else:
        girls.satellite._trace.trigger = "button"
    assert em_latewake.revoke(GIRLS, KITCHEN) == ""
    assert not girls.sent and not girls.device.cancel_event.is_set()


def test_a_dot_that_has_gone_has_no_turn_to_stop(monkeypatch):
    monkeypatch.setattr(em_state, "devices", {})
    assert em_latewake.revoke(GIRLS, KITCHEN) == "pending"


def test_a_turn_not_started_yet_never_starts(girls, monkeypatch):
    girls.satellite._turn_active = False
    monkeypatch.setattr(em_arbiter, "ha_cooldown", em_arbiter.HaWakeCooldown())
    assert em_latewake.revoke(GIRLS, KITCHEN) == "pending"
    arb = em_arbiter.WakeArbiter()

    async def go():
        # A button turn has no phrase and is not the wake that was taken.
        assert await em_arbiter.guard_ha_start(girls.device, "", arb) is True
        assert await em_arbiter.guard_ha_start(girls.device, "hey leo", arb) is False
        # Once: the next wake is its own.
        assert girls.device.wake_ceded_to == ""
    asyncio.run(go())
    assert girls.device.last_turn_outcome == "ceded"
    # No start recorded, so the Kitchen has no cooldown to wait out.
    assert em_arbiter.ha_cooldown.plan("hey leo", KITCHEN, 0.0, 2.05)["wait_s"] == 0.0
    assert not girls.sent


def test_a_duplicate_wake_retry_is_not_made_for_a_ceded_turn(girls):
    girls.device.wake_ceded_to = KITCHEN
    girls.device.voice_queue = asyncio.Queue()
    girls.satellite._duplicate_retry = True
    ran = []

    async def run_turn(**kw):
        ran.append(kw)
    asyncio.run(em_arbiter.after_ha_start(
        girls.device, girls.satellite, "hey leo", None, run_turn, 0, None, None))
    assert not ran


def test_taken_during_the_wake_check_it_stands_down_silently(env, monkeypatch):
    timeline, _ = env
    d = _device(timeline)
    finish = em_controller.em_wakeverify.finish

    async def taken(verify):
        answer = await finish(verify)
        d.wake_ceded_to = KITCHEN
        return answer
    monkeypatch.setattr(em_controller.em_wakeverify, "finish", taken)

    async def go():
        em_state.devices.update({d.device_id: d, "other": _device([], "other")})
        await em_controller._private_wake_turn(d, _ev())
    asyncio.run(go())
    kinds = _kinds(timeline)
    assert "listen_close:ceded" in kinds
    assert "turn" not in kinds and "listen_ack:" not in kinds


def test_the_controller_passes_the_window_and_the_hook(monkeypatch):
    seen = {}

    class Arb:
        last_why = ""

        async def contest(self, device_id, window_s, **kw):
            seen.update(kw)
            return device_id
    monkeypatch.setenv("EM_ARBITRATION_MODE", "nearest")
    monkeypatch.setattr(em_controller.em_multiwake, "arbiter", lambda phrase: Arb())
    d = _device([])
    d.wake_ceded_to = KITCHEN
    asyncio.run(em_controller._claim_wake(d, None, score=0.9))
    assert seen["same_utterance_s"] == 1.5
    assert seen["revoke"] is em_latewake.revoke
    assert d.wake_ceded_to == "", "a mark from an earlier wake does not stop this one"


def test_the_option_defaults_to_1500_and_zero_turns_it_off():
    key = "EM_ARBITRATION_SAME_UTTERANCE_MS"
    assert em_start.OPTION_ENV_VARS["arbitration_same_utterance_ms"] == key
    for raw, want in ((None, 1.5), ("", 1.5), ("x", 1.5), ("0", 0.0), ("800", 0.8)):
        env_ = {} if raw is None else {key: raw}
        assert em_arbiter.nearest_settings(env_)["same_utterance_s"] == want


def test_the_replay_report_runs_and_flags_nothing_that_day():
    lines = []
    total = replay.report(DATA, out=lines.append)
    assert total["groups"] == 9
    assert total["groups now answered by a quieter Dot"] == 0
    assert total["groups where window-off replay differs from the log"] == 0
    assert any("late_takeover: kitchen over girls" in line for line in lines)
