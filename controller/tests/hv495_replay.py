"""Replay a wake-arbitration.jsonl through the arbiter, before and after HV-495.

    python tests/hv495_replay.py LOG [--from 2026-12-28] [--to 2027-01-01]

Contests less than 2.5 s apart are one group; groups that two or more Dots
claimed are printed with the Dots that started a turn:

- before: the log's own winners, less late losers and replaced grants.
- after: the logged claims fed to the real WakeArbiter at their arrival times,
  on a virtual clock, with the HV-495 window on.

The same replay with the window off checks the simulation: where it disagrees
with the log, the group is marked SIM, and its "after" is worth less.

Each wake phrase has its own arbiter and the log does not name the phrase, so
phrases are told apart by their separate contest_id counters.

Assumed, because the log does not say: the early mark was 150 ms from 3 dB SNR
up (what the log's own early exits show), gains were
equal, no reply had begun when a louder copy arrived, the wake check accepted
every claim at once, and no winner was released (rejected, or finished) before
a late copy came.

A late copy heard more than LATE_COPY_HEARD_S from the winner is printed with
that gap ("heard 1.60s apart"), whether it was silenced or kept its turn.
"""

import argparse
import asyncio
import datetime as dt
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import em_arbiter  # noqa: E402
import em_claims  # noqa: E402
import em_listen  # noqa: E402

ROOMS = {
    "G090LF09646219E5": "boys", "G090LF11747306JA": "kitchen",
    "G090LF1073051TKD": "living", "G090LF09649200P3": "girls",
    "G090LF1072941E3F": "master", "G090LF118373032L": "garage",
    "G090LF09642108BA": "mbath",
}
GAP_S = 2.5
WINDOW_S = 0.3
SAME_S = em_arbiter.DEFAULT_SAME_UTTERANCE_MS / 1000.0
LATE = ("late_loser", "late_far_copy", "late_reply_started", "late_rejected")


def room(serial):
    return ROOMS.get(serial, str(serial))


def stamp(record):
    return dt.datetime.fromtimestamp(record["wall_time"])


def load(path):
    with open(path, encoding="utf-8") as fh:
        rows = [json.loads(line) for line in fh if line.strip()]
    rows.sort(key=lambda r: r["wall_time"])
    return rows


def split_arbiters(rows):
    """Set `arb` on each record: one value per contest_id counter."""
    last = []  # [contest_id, decided_at] per counter
    for r in rows:
        fits = [i for i, (cid, at) in enumerate(last)
                if cid == r["contest_id"] - 1 and at <= r["decided_at"]]
        if fits:
            i = max(fits, key=lambda i: last[i][1])
        else:
            i = len(last)
            last.append(None)
        last[i] = (r["contest_id"], r["decided_at"])
        r["arb"] = i
    return rows


def groups(rows):
    out = []
    for r in rows:
        if out and r["wall_time"] - out[-1][-1]["wall_time"] < GAP_S:
            out[-1].append(r)
        else:
            out.append([r])
    return [g for g in out if len({c["serial"] for r in g for c in r["claims"]}) > 1]


def claims_of(records):
    """Each claim once, in arrival order; a takeover's record repeats one."""
    seen = {}
    for r in records:
        for c in r["claims"]:
            seen.setdefault((c["serial"], c["heard_at"]), (c, r))
    return sorted(seen.values(), key=lambda cr: arrival(cr[0]))


def arrival(claim):
    return claim["heard_at"] + (claim["arrival_lag_s"] or 0.0)


def logged_starts(records):
    """(serial, arbiter) for every turn the log says was started."""
    replaced = Counter((r["replaced"], r["arb"]) for r in records if r.get("replaced"))
    out = []
    for r in records:
        if r["reason"] in LATE or not r["winner"]:
            continue
        key = (r["winner"], r["arb"])
        if replaced[key]:
            replaced[key] -= 1
        else:
            out.append(key)
    return sorted(out)


class VirtualLoop(asyncio.SelectorEventLoop):
    """A loop whose clock jumps to the next timer instead of waiting for it."""

    def __init__(self, start):
        super().__init__()
        self._now = start

    def time(self):
        return self._now

    def _run_once(self):
        if not self._ready:
            due = [h._when for h in self._scheduled if not h._cancelled]
            if due:
                self._now = max(self._now, min(due))
        super()._run_once()


def _playback(claim):
    """Contest arguments that reproduce the logged suspect_echo flag."""
    if claim["suspect_echo"]:
        return {"over_playback": claim["over_playback"],
                "external_playing": not claim["over_playback"]}
    if claim["over_playback"]:
        return {"over_playback": True, "playback_ref": (claim["level"] or 0.0) - 100.0}
    return {}


def simulate(records, same_s=SAME_S, revoke=None, checks=None):
    """(started, log): serials that started a turn and kept it, and the
    arbiter's own records, for one arbiter's part of a group.

    `checks` maps a serial to its wake check: (seconds from arrival, accepted).
    """
    todo = claims_of(records)
    knobs = next((r["window"] for r in records if r["window"]["hold_s"]), {
        "hold_s": 0.35, "min_wait_s": 0.15, "cap_s": 0.6})
    log, started = [], []

    def stop(loser, to):
        answer = revoke(loser, to) if revoke else "pipeline"
        if answer:
            started.remove(loser)
        return answer

    async def one(arb, claim):
        loop = asyncio.get_running_loop()
        await asyncio.sleep(arrival(claim) - loop.time())
        takes, accepted = (checks or {}).get(claim["serial"], (0.0, True))
        answers_at = loop.time() + takes

        async def check():
            await asyncio.sleep(max(0.0, answers_at - loop.time()))
            return accepted
        won = await arb.contest(
            claim["serial"], WINDOW_S, heard_at=claim["heard_at"],
            slack_s=em_listen.MAX_ARB_SLACK_S, hold_s=knobs["hold_s"],
            level=claim["level"], score=claim["score"], floor_db=claim["floor"],
            peak=claim["peak"], early_s=0.15, early_min_snr_db=3.0, mode="nearest",
            min_wait_s=knobs["min_wait_s"], cap_s=knobs["cap_s"],
            barge_score=claim.get("barge_score"), log_path="",
            same_utterance_s=same_s, revoke=stop, confirm=check, **_playback(claim))
        if won != claim["serial"]:
            return
        started.append(won)  # the wake is this Dot's; its turn waits for the check
        if not await check():
            arb.release(won)
            started.remove(won)

    async def main():
        arb = em_arbiter.WakeArbiter()
        await asyncio.gather(*(one(arb, c) for c, _ in todo))

    real = em_arbiter.append_decision
    em_arbiter.append_decision = lambda record, path: log.append(record)
    loop = VirtualLoop(min(arrival(c) for c, _ in todo) - 0.01)
    try:
        loop.run_until_complete(main())
    finally:
        loop.close()
        em_arbiter.append_decision = real
    return sorted(started), log


def replay_group(group, same_s=SAME_S):
    """The group's turns: logged, replayed with the window off, and on."""
    off, on, log = [], [], []
    for arb in sorted({r["arb"] for r in group}):
        part = [r for r in group if r["arb"] == arb]
        off += [(s, arb) for s in simulate(part, 0.0)[0]]
        won, records = simulate(part, same_s)
        on += [(s, arb) for s in won]
        log += [{**r, "arb": arb} for r in records]
    return logged_starts(group), sorted(off), sorted(on), log


def loudest(group, serial, arb):
    levels = [c["level"] for r in group if r["arb"] == arb
              for c in r["claims"] if c["serial"] == serial and c["level"] is not None]
    return max(levels, default=None)


def quieter(group, before, after):
    """(dropped Dot, its lead in dB) where a louder Dot no longer answers and
    the same phrase's turn is a quieter Dot's."""
    out = []
    for serial, arb in sorted(set(before) - set(after)):
        mine = loudest(group, serial, arb)
        kept = [loudest(group, s, a) for s, a in after if a == arb]
        kept = [v for v in kept if v is not None]
        if mine is not None and kept and mine > max(kept):
            out.append((serial, mine - max(kept)))
    return out


def wide_gaps(log):
    """(late Dot, granted Dot, seconds, silenced) for every claim that came in
    the arrival window but was heard outside LATE_COPY_HEARD_S of the grant.
    Each phrase has its own grant."""
    out, grants = [], {}
    for r in log:
        granted = grants.get(r["arb"])
        fresh = r["claims"][-1]
        if (granted is not None and fresh["serial"] != granted[0]["serial"]
                and arrival(fresh) - granted[1] <= SAME_S):
            gap = abs(fresh["heard_at"] - granted[0]["heard_at"])
            if gap > em_claims.LATE_COPY_HEARD_S:
                out.append((fresh["serial"], granted[0]["serial"], gap,
                            r["reason"] == "late_far_copy"))
        if r["reason"] not in LATE and r["winner"]:
            won = next(c for c in r["claims"] if c["serial"] == r["winner"])
            grants[r["arb"]] = (won, r["decided_at"])
    return out


def show(group, turns):
    def one(serial, arb):
        level = loudest(group, serial, arb)
        return room(serial) + ("" if level is None else f"({level:.1f})")
    return ", ".join(one(s, a) for s, a in turns) or "nobody"


def report(path, start=None, end=None, out=print):
    rows = split_arbiters(load(path))
    rows = [r for r in rows
            if (start is None or stamp(r).date() >= start)
            and (end is None or stamp(r).date() <= end)]
    total = Counter()
    for group in groups(rows):
        before, off, after, log = replay_group(group)
        reasons = Counter(r["reason"] for r in log)
        flags = quieter(group, before, after)
        total["groups"] += 1
        total["turns before"] += len(before)
        total["turns after"] += len(after)
        total["groups with 2+ turns before"] += len(before) > 1
        total["groups with 2+ turns after"] += len(after) > 1
        total["groups changed"] += before != after
        total["groups now answered by a quieter Dot"] += bool(flags)
        total["groups where window-off replay differs from the log"] += off != before
        total["late_takeover"] += reasons["late_takeover"]
        total["late_far_copy"] += reasons["late_far_copy"]
        out(f"\n== {stamp(group[0]):%m-%d %H:%M:%S}  "
            f"{'CHANGED' if before != after else 'same'}"
            f"{'  SIM' if off != before else ''}"
            f"{'  phrases=' + str(len({r['arb'] for r in group})) if len({r['arb'] for r in group}) > 1 else ''}")
        t0 = min(arrival(c) for c, _ in claims_of(group))
        for c, r in claims_of(group):
            snr = "?" if c["snr"] is None else f"{c['snr']:.1f}"
            out(f"   +{arrival(c) - t0:.2f}s {room(c['serial']):8} level={c['level']} "
                f"snr={snr} score={c['score'] or 0:.2f}"
                f"{' barge' if c.get('barge_score') is not None else ''}"
                f"{' echo' if c['suspect_echo'] else ''}  [#{r['contest_id']} {r['reason']}]")
        out(f"   before: {show(group, before)}")
        out(f"   after:  {show(group, after)}")
        for r in log:
            if r["reason"].startswith("late_") and r["reason"] != "late_loser":
                who = r["claims"][-1]["serial"]
                out(f"     {r['reason']}: {room(who)}"
                    + (f" over {room(r['replaced'])} ({r['takeover_basis']})"
                       if r.get("replaced") else f", {room(r['winner'])} keeps the turn"))
        for late, kept, gap, silenced in wide_gaps(log):
            total["heard over 1 s apart, kept its turn"] += not silenced
            total["heard over 1 s apart, clearly weaker, silenced"] += silenced
            out(f"     heard {gap:.2f}s apart: {room(late)} after {room(kept)}, "
                + ("clearly weaker, silenced" if silenced else "keeps its own turn"))
        for serial, lead in flags:
            out(f"   FLAG quieter Dot answers: {room(serial)} was {lead:.1f} dB louder")
    out("\n-- summary")
    for key, value in total.items():
        out(f"   {key}: {value}")
    return total


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("log")
    ap.add_argument("--from", dest="start", type=dt.date.fromisoformat)
    ap.add_argument("--to", dest="end", type=dt.date.fromisoformat)
    args = ap.parse_args()
    report(args.log, args.start, args.end)
