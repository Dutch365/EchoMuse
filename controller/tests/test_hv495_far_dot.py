"""HV-495: a far Dot's late copy of one "Hey Leo" does not get its own turn.

tests/data/hv495_contests.jsonl is the live arbitration log of 2027-01-01
(and groups of 2026-12-14 and 12-18), verbatim but for `at`, the local time
each group is known by. Contest 32/33 of 2026-12-11 is older than the log, so
its numbers and timing are test_hv114_arbitration's. hv495_replay feeds its claims to the real WakeArbiter at their logged arrival times, on a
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
import em_claims  # noqa: E402
import em_esphome  # noqa: E402
import em_latewake  # noqa: E402
import em_noreply  # noqa: E402
import em_start  # noqa: E402
import em_state  # noqa: E402
import hv495_replay as replay  # noqa: E402
import test_hv114_arbitration as hv114  # noqa: E402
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
    # The Kitchen took over the Girls Room's turn, beside the Living Room's.
    ("15:55:09", {LIVING, KITCHEN}, {LIVING}, {GIRLS, MASTER, KITCHEN}),
    ("15:55:39", {LIVING, GIRLS}, {LIVING}, {GIRLS}),
    ("15:56:30", {LIVING, MASTER}, {LIVING}, {MASTER, GIRLS}),
    ("15:56:50", {LIVING, MASTER}, {LIVING}, {MASTER}),
    ("17:05:48", {LIVING, KITCHEN}, {LIVING}, {KITCHEN}),
    ("12-18 13:59:35", {KITCHEN, LIVING}, {KITCHEN}, {LIVING}),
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
    assert stopped == [(GIRLS, KITCHEN)], "the Living Room stops nobody"
    record = next(r for r in log if r["reason"] == "late_takeover")
    assert record["winner"] == KITCHEN and record["replaced"] == GIRLS
    assert record["stopped"] == "pipeline" and record["takeover_basis"] == "snr"
    # The Living Room came 1.33 s after the Kitchen took the turn, but heard
    # it 1.60 s later and as clearly: it was the Dot that got "Pause the TV".
    assert started == sorted([KITCHEN, LIVING])
    assert (LIVING, "only") in reasons(log)
    # The Master Bedroom is then the Living Room's copy: 0.62 s, far weaker.
    assert (MASTER, "late_far_copy") in reasons(log)


def test_1214_a_louder_copy_heard_over_a_second_later_keeps_its_turn():
    rows = contest("12-14 21:51:38")
    stopped = []
    started, log = replay.simulate(
        rows, revoke=lambda loser, to: stopped.append(loser) or "pipeline")
    assert started == replay.simulate(rows, 0.0)[0] == sorted([KITCHEN, LIVING])
    assert not stopped and [why for _, why in reasons(log)] == ["only", "only"]


@pytest.mark.parametrize("at, loser, winner", [
    ("14:01:51", GIRLS, LIVING), ("14:26:44", MASTER, KITCHEN),
    ("17:05:58", GIRLS, LIVING), ("12-18 10:29:13", KITCHEN, LIVING),
])
def test_takeovers_before_the_grant_is_told_are_unchanged(at, loser, winner):
    rows = contest(at)
    off, on = _untimed(replay.simulate(rows, 0.0)), _untimed(replay.simulate(rows))
    assert off == on
    assert on[0] == [winner]
    assert reasons(on[1]) == [(loser, "only"), (winner, "takeover")]


def test_1218_a_late_loser_is_unchanged():
    rows = contest("12-18 12:32:30")
    off, on = _untimed(replay.simulate(rows, 0.0)), _untimed(replay.simulate(rows))
    assert off == on
    assert on[0] == [KITCHEN]
    assert reasons(on[1]) == [(KITCHEN, "only"), (LIVING, "late_loser")]


# Contest 32/33, 2026-12-11 14:49:14: the near Kitchen's claim lands 181 ms
# after the far Living Room left at the early mark.

def _hv114(monkeypatch, answer, **kw):
    """HV-114's replay with the HV-495 window on. `answer` is what stopping
    the Living Room's turn returns, "" once its reply has begun."""
    stopped = []
    monkeypatch.setitem(hv114.LIVE, "same_utterance_s", replay.SAME_S)
    monkeypatch.setitem(hv114.LIVE, "revoke",
                        lambda loser, to: stopped.append((loser, to)) or answer)
    won_lr, won_k, first, record, _ = hv114._replay_1449(**kw)
    assert first["early_exit"] is True and first["winner"] == LIVING
    return won_lr, won_k, record, stopped


def test_hv114_the_kitchen_still_takes_the_turn_before_anyone_is_told(monkeypatch):
    won_lr, won_k, record, stopped = _hv114(monkeypatch, "pipeline")
    assert won_lr == won_k == KITCHEN and not stopped, "no turn had started"
    assert record["reason"] == "takeover" and record["takeover_basis"] == "level"


def test_hv114_the_grant_stands_once_the_reply_has_begun(monkeypatch):
    won_lr, won_k, record, _ = _hv114(monkeypatch, "", mark_pipeline=True)
    assert won_lr == won_k == LIVING
    assert record["reason"] == "late_reply_started"


def test_hv114_a_pipeline_with_no_reply_yet_is_stopped(monkeypatch):
    """HV-495 changed this on purpose, as at 16:35:42: a started pipeline
    alone no longer protects the far Dot from one 7.8 dB louder."""
    won_lr, won_k, record, stopped = _hv114(monkeypatch, "pipeline", mark_pipeline=True)
    assert won_lr == LIVING and won_k == KITCHEN
    assert stopped == [(LIVING, KITCHEN)], "told it won, then stopped"
    assert record["reason"] == "late_takeover" and record["takeover_basis"] == "level"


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


@pytest.mark.parametrize("gap, level, snr, turns", [
    (1.0, -50.0, 14.0, 1),   # as strong, and near enough to be the same words
    (1.1, -50.0, 14.0, 2),   # as strong, but its own request
    (1.1, -55.0, 8.1, 2),    # 5.9 dB weaker is not clearly weaker
    (1.1, -55.0, 8.0, 1),
    (1.1, -49.0, 8.0, 2),    # lower SNR in a noisier room, but heard louder
    (1.1, -56.0, None, 1),   # no SNR: by level
    (1.1, -55.9, None, 2),
    (1.1, -30.0, 34.0, 2),   # far louder: its own turn, and it stops nobody
])
def test_heard_over_a_second_apart_only_a_clearly_weaker_copy_is_silenced(
        gap, level, snr, turns):
    rows = [claim(LIVING, 10.0, -50.0, 14.0), claim(GIRLS, 10.0 + gap, level, snr)]
    stopped = []
    started, _ = replay.simulate(
        rows, revoke=lambda loser, to: stopped.append(loser) or "pipeline")
    assert len(started) == turns and not stopped


@pytest.mark.parametrize("level, snr, contests", [
    (-58.0, 3.0, 2), (-70.0, -4.0, 1)])
def test_the_heard_limit_also_holds_for_an_open_contest(level, snr, contests):
    # The Living Room is too faint to leave early; the Kitchen's claim arrives
    # inside its hold but was heard 1.2 s before it.
    rows = [claim(LIVING, 10.0, -60.0, 2.5, lag=0.05),
            claim(KITCHEN, 10.1, level, snr, lag=1.35)]
    started, log = replay.simulate(rows)
    assert len(log) == contests and len(started) == contests


def test_clearly_weaker_needs_something_to_compare():
    C = em_arbiter.Claim
    winner = C(0.0, "a", -50.0, floor_db=-64.0, gains=(1,))
    def weaker(fresh):
        return em_claims.clearly_weaker(fresh, winner, {}, 6.0)
    assert not weaker(C(0.0, "b", None))
    assert not weaker(C(0.0, "b", -80.0, gains=(2,)))
    assert weaker(C(0.0, "b", -80.0, gains=(1,)))
    # Room offsets count, as everywhere SNR is compared.
    assert not em_claims.clearly_weaker(
        C(0.0, "b", -60.0, floor_db=-68.0), winner, {"b": 1.0}, 6.0)


# ── The louder Dot's wake check comes first ──────────────────────────────────

def _takeover(*more, checks):
    """Girls granted at 10.05, Kitchen clearly louder at 10.6."""
    rows = [claim(GIRLS, 10.0, -75.0, 9.0, lag=0.0),
            claim(KITCHEN, 10.6, -46.0, 20.0), *more]
    stopped = []
    started, log = replay.simulate(
        rows, checks=checks,
        revoke=lambda loser, to: stopped.append((loser, to)) or "pipeline")
    return started, stopped, log


def test_a_rejected_louder_dot_leaves_the_earlier_turn_alone():
    started, stopped, log = _takeover(checks={KITCHEN: (0.8, False)})
    assert started == [GIRLS] and not stopped
    assert reasons(log) == [(GIRLS, "only"), (KITCHEN, "late_rejected")]
    # The grant is still the Girls Room's: a weaker copy after the rejection
    # stays quiet.
    started, stopped, log = _takeover(
        claim(MASTER, 11.45, -76.0, 4.0, lag=0.9), checks={KITCHEN: (0.3, False)})
    assert started == [GIRLS] and not stopped
    assert log[-1]["reason"] == "late_far_copy" and log[-1]["winner"] == GIRLS


def test_an_accepted_louder_dot_takes_over_when_its_check_answers():
    started, stopped, log = _takeover(checks={KITCHEN: (0.8, True)})
    assert started == [KITCHEN] and stopped == [(GIRLS, KITCHEN)]
    assert log[-1]["reason"] == "late_takeover"
    assert log[-1]["decided_at"] == pytest.approx(11.4)


def test_the_earlier_dot_rejected_meanwhile_leaves_the_louder_one_the_turn():
    started, stopped, log = _takeover(
        checks={GIRLS: (1.0, False), KITCHEN: (0.8, True)})
    assert started == [KITCHEN] and not stopped
    assert reasons(log) == [(GIRLS, "only"), (KITCHEN, "only")]


@pytest.mark.parametrize("accepted, turns", [(True, [KITCHEN]), (False, [GIRLS, LIVING])])
def test_a_copy_of_a_dot_still_being_checked_waits_for_the_answer(accepted, turns):
    """Heard 1.3 s after the Girls Room, so not its copy, but 0.8 s after the
    Kitchen: two Dots must not answer the Kitchen's words."""
    started, stopped, log = _takeover(
        claim(LIVING, 11.3, -52.0, 16.0, lag=0.0), checks={KITCHEN: (1.2, accepted)})
    assert started == sorted(turns)
    assert stopped == ([(GIRLS, KITCHEN)] if accepted else [])
    assert (LIVING, "late_far_copy" if accepted else "only") in reasons(log)


def test_two_louder_dots_checked_at_once_leave_one_turn():
    for first, second in ((0.3, 0.6), (0.6, 0.3)):
        started, stopped, _ = _takeover(
            claim(LIVING, 10.65, -47.0, 19.0),
            checks={KITCHEN: (first, True), LIVING: (second, True)})
        assert len(started) == 1 and started[0] in (KITCHEN, LIVING)
        assert [loser for loser, _ in stopped] == [GIRLS]


def test_a_separate_request_granted_during_the_check_is_left_alone():
    """The Master Bedroom's own request is granted while the Kitchen is being
    checked. The Kitchen still takes the Girls Room's turn, and only that."""
    started, stopped, log = _takeover(
        claim(MASTER, 11.7, -40.0, 30.0, lag=0.0), checks={KITCHEN: (1.6, True)})
    assert started == sorted([KITCHEN, MASTER])
    assert stopped == [(GIRLS, KITCHEN)]
    assert log[-1]["reason"] == "late_takeover" and log[-1]["replaced"] == GIRLS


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
    assert asyncio.run(seen["confirm"]()) is True, "no wake check is an accept"
    assert d.wake_ceded_to == "", "a mark from an earlier wake does not stop this one"


@pytest.fixture
def real_claims(monkeypatch):
    """_claim_wake against a real arbiter, for Dots with no turn running yet."""
    monkeypatch.setenv("EM_ARBITRATION_MODE", "nearest")
    monkeypatch.setenv("EM_WAKE_ARBITRATION_LOG", "")
    monkeypatch.setattr(em_controller, "_arbitration_hold", lambda: 0.35)
    monkeypatch.setattr(em_controller.em_reliability, "_cool", {})
    monkeypatch.setattr(em_esphome, "get_server", lambda _id: None)
    arb = em_arbiter.WakeArbiter()
    monkeypatch.setattr(em_controller.em_multiwake, "arbiter", lambda phrase: arb)
    dots = {s: _device([], s) for s in (GIRLS, MASTER, KITCHEN)}
    monkeypatch.setattr(em_state, "devices", dots)
    for d in dots.values():
        d.noise_floor = 0.0001  # -80 dBFS
        d.wake_ceded_to = "an earlier wake"

    def go(serial, level, verify=None):
        now = asyncio.get_running_loop().time()
        return em_controller._claim_wake(
            dots[serial], now, (level, level), score=0.9, verify=verify)
    return types.SimpleNamespace(dots=dots, claim=go)


def test_a_takeover_as_the_contest_resolves_is_not_erased(real_claims):
    """The Master Bedroom joins the Girls Room's contest and wins it. Before
    it has resumed, the Kitchen's louder claim takes the turn."""
    async def girls_then_kitchen():
        won = await real_claims.claim(GIRLS, -77.0)
        # Same tick as the decision: the Master Bedroom has not run yet.
        return won, await real_claims.claim(KITCHEN, -45.0)

    async def go():
        return await asyncio.gather(
            girls_then_kitchen(), real_claims.claim(MASTER, -70.0))
    (girls_won, kitchen_won), master_won = asyncio.run(go())
    assert girls_won == master_won == MASTER and kitchen_won == KITCHEN
    assert em_arbiter.take_ceded(real_claims.dots[MASTER]) == KITCHEN
    assert em_arbiter.take_ceded(real_claims.dots[KITCHEN]) == ""


@pytest.mark.parametrize("accepted", [True, False])
def test_the_controller_revokes_only_on_its_own_wake_checks_accept(real_claims, accepted):
    async def go():
        assert await real_claims.claim(MASTER, -70.0) == MASTER
        answer = asyncio.get_running_loop().create_future()

        async def check():
            return await answer
        verify = asyncio.create_task(check())
        kitchen = asyncio.create_task(real_claims.claim(KITCHEN, -45.0, verify))
        await asyncio.sleep(0.05)
        master = real_claims.dots[MASTER]
        assert not kitchen.done() and not master.wake_ceded_to, "nobody stopped yet"
        answer.set_result(accepted)
        # Rejected, it is told it won, so that _private_wake_turn rejects it.
        assert await kitchen == KITCHEN
        assert await em_controller.em_wakeverify.finish(verify) is accepted
        assert em_arbiter.take_ceded(master) == (KITCHEN if accepted else "")
    asyncio.run(go())


def test_the_option_defaults_to_1500_and_zero_turns_it_off():
    key = "EM_ARBITRATION_SAME_UTTERANCE_MS"
    assert em_start.OPTION_ENV_VARS["arbitration_same_utterance_ms"] == key
    for raw, want in ((None, 1.5), ("", 1.5), ("x", 1.5), ("0", 0.0), ("800", 0.8)):
        env_ = {} if raw is None else {key: raw}
        assert em_arbiter.nearest_settings(env_)["same_utterance_s"] == want


def test_the_replay_report_runs_and_flags_nothing():
    lines = []
    total = replay.report(DATA, out=lines.append)
    assert total["groups"] == 14
    assert total["groups now answered by a quieter Dot"] == 0
    assert total["groups where window-off replay differs from the log"] == 0
    assert any("late_takeover: kitchen over girls" in line for line in lines)
    assert any("heard 1.60s apart: living after kitchen, keeps its own turn" in line
               for line in lines)
