"""HV-114: the closer, louder Dot wins even when its claim lands after an
early exit, and a log file that cannot be written says why, once.

Replays contest 32/33 from the live controller log, 2026-12-11 14:49:14 MST:
Living Room (far) scored 0.873 at -54.7 dBFS, SNR 16.2, arrival lag 107 ms,
and left at the early mark alone. Kitchen (near) heard the same utterance
23 ms later at -46.9 dBFS (7.8 dB louder), SNR 14.3 (noisier room), score
0.994, and its claim arrived 309 ms after it was heard (its cooled claim
waited for the wake verify). The SNR-only takeover kept Living Room.
"""

import asyncio
import errno
import logging

import em_arbiter
import em_listen
from em_arbiter import Claim, WakeArbiter, pick_nearest, takeover_basis

LR = "G090LF1073051TKD"
KITCHEN = "G090LF11747306JA"
# The installed knobs that produced contest 32 (record: hold 0.35,
# min_wait 0.15, cap 0.6, decided 151 ms after heard = early_s 0.15).
LIVE = dict(
    hold_s=0.35, mode="nearest", min_wait_s=0.15, cap_s=0.60, early_s=0.15,
    takeover=True, takeover_max_s=0.25, takeover_margin_db=6.0,
    early_snr_gate=True, early_min_snr_db=8.0, log_path="",
    slack_s=em_listen.MAX_ARB_SLACK_S,
)


def _lr(heard, **kw):
    return dict(heard_at=heard, level=-54.7, floor_db=-70.9, score=0.87344027, **kw)


def _kitchen(heard, **kw):
    return dict(heard_at=heard, level=-46.9, floor_db=-61.2, score=0.99406123, **kw)


def _replay_1449(mark_pipeline=False):
    async def main():
        arb = WakeArbiter()
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        heard_lr = t0 - 0.107
        lr = asyncio.create_task(arb.contest(LR, 0.3, **_lr(heard_lr), **LIVE))
        # Kitchen arrives 309 ms after it heard, which was 23 ms after LR.
        heard_k = heard_lr + 0.0226
        await asyncio.sleep(max(0.0, heard_k + 0.309 - loop.time()))
        first_record = arb.last_record
        if mark_pipeline:
            arb.mark_pipeline_started()
        kitchen = asyncio.create_task(arb.contest(KITCHEN, 0.3, **_kitchen(heard_k), **LIVE))
        won_k = await kitchen
        won_lr = await lr
        return won_lr, won_k, first_record, arb.last_record, loop.time() - t0
    return asyncio.run(main())


def test_1449_replay_kitchen_takes_the_turn():
    won_lr, won_k, first, record, _ = _replay_1449()
    # The lone claim still left at the early mark, as live.
    assert first["early_exit"] is True and first["winner"] == LR
    # Both claimants are told Kitchen: Living Room cedes, one turn only.
    assert won_lr == won_k == KITCHEN
    assert record["reason"] == "takeover"
    assert record["close_reason"] == "takeover"
    assert record["takeover_from"] == LR
    assert record["takeover_basis"] == "level"
    assert record["winner"] == KITCHEN
    assert {c["serial"] for c in record["claims"]} == {LR, KITCHEN}


def test_1449_after_the_pipeline_started_the_grant_stands():
    won_lr, won_k, _, record, _ = _replay_1449(mark_pipeline=True)
    assert won_lr == won_k == LR
    assert record["reason"] == "late_loser"


def test_1449_in_one_contest_the_louder_dot_wins_too():
    """Same numbers inside one contest pick the same Dot (no timing lottery)."""
    claims = [
        Claim(0.0, LR, -54.7, score=0.873, floor_db=-70.9),
        Claim(0.0226, KITCHEN, -46.9, score=0.994, floor_db=-61.2),
    ]
    won, why = pick_nearest(claims, level_lead_db=6.0)
    assert (won.device_id, why) == (KITCHEN, "level_lead")
    # Without the lead rule (direct callers' default) SNR still decides.
    won, why = pick_nearest(claims)
    assert (won.device_id, why) == (LR, "loudest")


def test_takeover_basis_rules():
    granted = Claim(0.0, "a", -54.7, score=0.87, floor_db=-70.9)
    # Louder by the margin: level.
    assert takeover_basis(Claim(0.0, "b", -46.9, score=0.99, floor_db=-61.2),
                          granted, {}, 6.0) == "level"
    # Louder by less than the margin, SNR lower: keep the grant.
    assert takeover_basis(Claim(0.0, "b", -50.0, score=0.99, floor_db=-61.2),
                          granted, {}, 6.0) is None
    # SNR lead alone.
    assert takeover_basis(Claim(0.0, "b", -54.0, score=0.5, floor_db=-80.0),
                          granted, {}, 6.0) == "snr"
    # Tie-ish level and SNR, clearly higher score.
    assert takeover_basis(Claim(0.0, "b", -54.5, score=0.99, floor_db=-70.5),
                          granted, {}, 6.0) == "score"
    # Tie-ish, score barely higher: keep.
    assert takeover_basis(Claim(0.0, "b", -54.5, score=0.89, floor_db=-70.5),
                          granted, {}, 6.0) is None
    # Different gains: levels are not comparable.
    g1 = granted._replace(gains=(1, 2))
    assert takeover_basis(Claim(0.0, "b", -40.0, gains=(3, 4), score=0.99,
                                floor_db=-50.0), g1, {}, 6.0) is None


def test_unwritten_log_names_errno_and_is_rate_limited(caplog, tmp_path):
    em_arbiter._unwritten_warned.clear()
    logger = logging.getLogger("echomuse.arbiter")
    exc = OSError(errno.EROFS, "Read-only file system: '/share/leo/logs/x'")
    path = str(tmp_path / "x.jsonl")
    with caplog.at_level(logging.WARNING, logger="echomuse.arbiter"):
        assert em_arbiter.warn_unwritten(logger, "wake-arbitration", path, exc, now=100.0)
        assert not em_arbiter.warn_unwritten(logger, "wake-arbitration", path, exc, now=200.0)
        assert em_arbiter.warn_unwritten(logger, "wake-arbitration", path, exc, now=800.0)
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 2
    assert "OSError" in lines[0] and "EROFS" in lines[0] and f"errno={errno.EROFS}" in lines[0]
    # The exception text (which carries the path) is not logged.
    assert "Read-only file system" not in lines[0]
    em_arbiter._unwritten_warned.clear()


def test_append_decision_writes_one_line(tmp_path):
    path = tmp_path / "wake-arbitration.jsonl"
    em_arbiter.append_decision({"contest_id": 1, "close_reason": "takeover"}, str(path))
    em_arbiter.append_decision({"contest_id": 2}, str(path))
    assert len(path.read_text().splitlines()) == 2


def test_addon_maps_share_writable():
    import yaml
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    for channel in ("controller", "controller-ea"):
        cfg = yaml.safe_load((root / channel / "config.yaml").read_text())
        share = [m for m in cfg["map"] if isinstance(m, dict) and m.get("type") == "share"]
        assert share and share[0].get("read_only") is False, channel
