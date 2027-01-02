"""
em_arbiter.py — multi-device wake arbitration
==============================================

When one utterance wakes more than one Echo (open-plan rooms, hallways),
every device that scored above threshold starts its own voice turn. The
result is not merely duplicated answers: each device then hears the
others' TTS through the room, transcribes it as a follow-up, and HA's
`continue_conversation` reopens the mic — a self-feeding loop that ran
for ~70 seconds on 2026-07-20 before a no-speech timeout broke it.

**First detector wins.** The first device to cross threshold claims the
utterance immediately and answers with zero added latency. Any other
device detecting within `window_s` of that claim loses and stands down.
No one ever waits.

**Only devices that can serve a turn get here.** Detection order is a
proximity proxy and says nothing about whether Home Assistant is connected
to that device, so an Echo with no pipeline behind it would otherwise win
on nearness and then fail — silencing one that was ready. The caller
(`em_controller.wake_word_listener`) stands such a device down before it
claims, via `em_esphome.can_serve_turn`. That check is deliberately NOT
repeated here: this module knows nothing of HA, and a second copy of the
rule is one that can disagree with the first.

Why not "best SNR", which this module did until 2026-07-20: it forced
every wake to wait out the whole window (~364ms measured, on every
device, because the gate was "2+ devices *connected*" rather than "in
earshot"), and the field data showed the metric was wrong anyway. On the
three-way trigger that exposed all this, SNR at detection was
0.9 / 1.15 / 0.93 — statistically indistinguishable — and the SNR winner
(Lounge) produced "What's the technique?" while the *first* detector
(Office) produced the correct "What's the weather like today?". Sound
reaches the nearer microphone sooner and louder, so it crosses threshold
sooner; detection order is a better proximity proxy than a ratio of two
noisy RMS estimates, and it is free.

`window_s` is now purely a suppression window, not a wait: it bounds how
long a claim silences other devices. It should comfortably exceed the
spread between devices hearing one utterance (~200ms observed, driven by
the device's 160ms mic batching) without being so long that a genuinely
separate wake in another room gets swallowed.

**Claims are compared by when the audio was HEARD, not when the claim
arrived** (docs/listening.md, "Arbitration"). An Echo detecting its own wake
reports how long ago it captured the audio, and a message can spend a second
or more in a TCP retransmit on this fleet's links (#139). Compared by arrival,
the near Echo's late claim fell outside the winner's window, read as a new
utterance, and started a second answer. So each claim carries `heard_at`, a
claim loses if it was heard within `window_s` of the winner's, and the
winner's claim is held for `window_s + slack_s` so a late claim still finds
it. A granted claim is never revoked — that would cut off a turn already
listening. Without `heard_at` a claim is heard on arrival, which is exactly
the old behaviour.

**A mixed fleet holds its claims** (Wil, 2026-09-24). When some Echoes
detect the wake word themselves and others are scored here, the two paths
reach this module at different speeds, so first-to-arrive is not
first-to-hear: on 2026-09-24 an Echo 10m away, detecting on the device,
claimed 16ms before the one a metre from the speaker, which was scored here
as a barge-in, and took the turn. `contest()` holds the first claim until
`hold_s` after it was heard, collects every claim heard within the window by
then, and grants the one heard earliest. Nothing is revoked: nobody holds the
utterance until the contest is decided. A fleet whose Echoes all detect the
same way races on equal terms, so it does not wait — `contest()` with
`hold_s=0` is exactly `claim()`.

**Every contest is held, and loudness and time decide it together** (Wil,
2026-10-05 and 2026-10-06, #747). First-to-hear alone turned out to be decided
by timing noise: the scorer works in 80ms frames on a grid that starts at a
different moment on each Echo, so three Echoes side by side, hearing one word
within a millisecond, reported it 89 to 113ms apart (measured 2026-10-06), and
one of them was 53-55ms behind another on every wake. Sound covers a metre in
3ms, so that noise is larger than any real difference in a house. In one
house's twelve contested wakes the nearest Echo heard the word 54 to 164ms
AFTER the winner in four of them, while being 11 to 26dB louder than every
other Echo in all twelve.

So whenever two or more Echoes can claim, the first claim is held `hold_s`
from when it was heard, and `pick()` gives the turn to the loudest. There is
no margin: what has to be right is the ROOM (Wil, 2026-10-06: "if I had
multiple Echoes in the same room I'm probably not going to care which answers
me"), and between rooms the lead is large, 9.7dB at the least in that house's
fourteen contested wakes. Inside one room levels sit within a decibel or two
and the choice between those Echoes is arbitrary, which is acceptable; a
margin would only hand those cases back to the frame grid. An exact tie
breaks on wake score, then on who was heard first. When every claim carries
a noise floor, loudness is speech above that floor (level minus floor);
otherwise it is the level itself.

Loudness is `level` from em_wakelevel, the energy mean over the wake's window:
post-AEC, AGC never runs on the wake stream, and the mic gain setting is
divided out. It moved less from wake to wake than the single loudest frame
did (0.8dB against 1.9dB over ten side-by-side wakes), and on matched capture
settings three Echoes agreed on it to within 2.7dB. It is only used when
it can be trusted: the contest goes back to earliest-heard when any claim has
no level (older firmware), when a claim was heard over that Echo's own
playback (the reading includes the reply or the music), or when the Echoes'
MICPGA and digital gain settings differ (those are not divided out). A weak
microphone is NOT caught here: it reads quiet and would lose to a louder Echo
further away. The answer to that is the per-Echo check against its other six
mics (#731), not a wider margin.

NOT handled yet: an emOS Echo captures about 6dB below a FireOS 5 one (#806),
so in a fleet with both the FireOS Echo is favoured by that much.

This is not the best-SNR-after-a-wait design removed on 2026-07-20. That one
waited on every wake in every fleet and ranked by a ratio that could not tell
Echoes apart (0.9/1.15/0.93). This one measures something that separates them
by 11dB or more, and keeps time as the answer whenever it does not.

**One utterance is also bounded by ARRIVAL** (HV-495, nearest mode only).
`window_s` compares heard times, and the copies of one "Hey Leo" are often
heard 0.3-1.8 s apart: a far Dot crosses late, or dates its wake late. Each
such copy opened its own contest and won it as "only" (2027-01-01 16:35:42:
the Girls Room answered at -75.6 dBFS while the Kitchen heard -46.5). So
another Dot's claim that arrives within `same_utterance_s` of the contest
opening, or of the grant, is the same utterance if it was heard within
LATE_COPY_HEARD_S of the winner. In an open contest it joins. After the grant
it loses (`late_far_copy`) unless it leads the winner by the takeover margin in
level or SNR; then, once its own wake check accepts it (`confirm`), it takes
the turn (`late_takeover`), and `revoke` stops the quieter winner's turn if
that has not begun its reply. Until the check answers the earlier turn carries
on, and a rejected claim leaves it alone (`late_rejected`). That is the one
case where a told winner is revoked; a louder or similar earlier winner never
is (HV-255). Heard further apart than that, it is a copy only when clearly
weaker, and never revokes: otherwise it is a request of its own and gets its
own contest (the same 16:35:42: the Living Room, heard 1.60 s after the
Kitchen and about as clearly, was the Dot that got "Pause the TV"). Barge-ins
are outside the rule on both sides. 0 turns it off.

Pure asyncio, no imports from the rest of the controller but em_claims — unit-tested
in tests/test_arbiter.py.

`score_hook`, when set, sees the claims and the loudness winner after
`pick()` and may name a different winner. None leaves `pick()` as the
only decision. The default install logs a shadow score and returns None.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import time

from em_claims import (  # noqa: F401 — Claim and takeover_basis are read here
    DEFAULT_MIN_SNR_DB, LATE_COPY_HEARD_S, Claim, _adj_snr, _copy_of, _heard_near,
    _levels_comparable, _snr, _suspect, clearly_weaker, late_takeover_basis,
    takeover_basis,
)

log = logging.getLogger("echomuse.arbiter")

# Nearest-Dot contest (2026-10-29). legacy is the 250 ms hold and pick().
# shadow runs that path and logs the nearest winner. nearest waits
# max(heard + hold, arrival + min_wait), capped, and returns pick_nearest().
MODES = ("legacy", "shadow", "nearest")
TIE_DB = 0.05
EARLY_LAG_S = 0.15
DEFAULT_HOLD_S = 0.35
DEFAULT_MIN_WAIT_S = 0.15
DEFAULT_CAP_S = 0.60
DEFAULT_ECHO_MARGIN_DB = 6.0
DEFAULT_ECHO_SOLO_MIN = 0.85
# HV-389: a barge-in at or above this takes the turn when no other Dot heard
# the person cleanly. Speech over a reply scores 0.3-0.5 (em_barge), so the
# solo bar above refused nearly every one: contest 9 (2026-12-27, 0.532)
# stopped the reply and then listened to nobody. A Dot's own reply has scored
# 0.184 at most. Equal to the bargeInThreshold default, so at the default
# every barge that stops a reply also listens; only a Dot set lower can stop
# without listening, in the range its own voice reaches.
BARGE_TURN_MIN_SCORE = 0.25
DEFAULT_ECHO_HANDOFF_MARGIN_DB = 6.0
# A suspect with no playback reference that leads the best clean claim by
# more than this, and scores at the solo bar, is the person. Below it the
# handoff stands. Contest 142's 6.7 dB lead stays a handoff.
DEFAULT_ECHO_OVERRIDE_DB = 10.0
# Own playback that ended more than this long before the wake is not
# "over playback". The device barge flag can still be set after the
# controller has already logged playback complete.
DEFAULT_PLAYBACK_TAIL_S = 0.5
# A lone claim leaves at the early mark only at this SNR, and only when it
# is not an echo. Below the bar the contest waits out the hold. 0 with the
# gate off is the arrival-based early exit from 2.26.9.
DEFAULT_EARLY_MIN_SNR_DB = 8.0
DEFAULT_TAKEOVER_MAX_S = 0.25
DEFAULT_TAKEOVER_MARGIN_DB = 6.0
# HV-495: another Dot's claim arriving this soon after the contest opened or
# the turn was granted is the same utterance, if LATE_COPY_HEARD_S allows.
DEFAULT_SAME_UTTERANCE_MS = 1500
# Home Assistant drops a second pipeline for the same phrase inside 2 s
# (WAKE_WORD_COOLDOWN). 2.05 clears that edge.
DEFAULT_HA_WAKE_COOLDOWN_S = 2.05
DEFAULT_LOG = "/share/leo/logs/wake-arbitration.jsonl"

# (entries, loudness_winner) -> device id, or None to keep the loudness winner.
# Assigned by em_reliability. This module does not import that one.
score_hook = None

# _after_grant: the claim's wake check accepted it, but the grant changed
# while it ran. Decide again.
_RETRY = object()

# device_id -> this wake's audio matched leo_self. Cleared when it does not.
_leo_self_hits: dict = {}


def note_leo_self(device_id: str, matched: bool) -> None:
    """Record a leo_self match for the next claim from this Dot."""
    if matched:
        _leo_self_hits[device_id] = True
    else:
        _leo_self_hits.pop(device_id, None)


def leo_self_of(device_id: str) -> bool:
    return bool(_leo_self_hits.get(device_id))


def _primary(claim: Claim, use_snr: bool) -> float:
    """Speech above the noise floor when every claim has one, else the level."""
    if use_snr:
        return claim.level - claim.floor_db
    return claim.level


def pick(claims: list) -> tuple:
    """
    (winner, why) among claims for one utterance.

    The loudest wins: speech level above the noise floor when every claim
    carries a floor, otherwise the level itself. A louder room beats a
    higher score and an earlier hearing. Equal loudness breaks on wake
    score, then on who was heard first. Without levels that can be compared
    the earliest heard wins. `why` is for the log line.
    """
    earliest = min(claims, key=lambda c: c.heard)
    if len(claims) < 2:
        return earliest, "only claim"
    if any(c.level is None for c in claims):
        return earliest, "earliest heard; a level is missing"
    if any(c.over_playback for c in claims):
        return earliest, "earliest heard; one was heard over playback"
    if len({c.gains for c in claims}) > 1:
        return earliest, "earliest heard; gain settings differ"
    use_snr = all(c.floor_db is not None for c in claims)
    # Heard order first, then loudness, so an equal level keeps the claim
    # that was heard first. Both sorts are stable.
    ordered = sorted(claims, key=lambda c: c.heard)
    ordered.sort(key=lambda c: _primary(c, use_snr), reverse=True)
    best, second = ordered[0], ordered[1]
    lead = _primary(best, use_snr) - _primary(second, use_snr)
    if (lead == 0 and best.score is not None and second.score is not None
            and best.score != second.score):
        tied = [c for c in ordered
                if _primary(c, use_snr) == _primary(best, use_snr)
                and c.score is not None]
        best = max(tied, key=lambda c: (c.score, -c.heard))
        return best, f"wake score {best.score:.2f}"
    unit = "dB SNR" if use_snr else "dB"
    return best, f"loudest by {lead:.1f}{unit}"


def arbitration_mode(env=None) -> str:
    """`legacy`, `shadow`, or `nearest`. Anything else is shadow."""
    raw = os.environ if env is None else env
    text = str(raw.get("EM_ARBITRATION_MODE", "") or "").strip().lower()
    if text in MODES:
        return text
    return "shadow"


def _bool_opt(raw, default: bool) -> bool:
    """Missing or blank keeps `default`. 0/false/off is off; 1/true/on is on."""
    if raw is None or str(raw).strip() == "":
        return default
    text = str(raw).strip().lower()
    if text in ("0", "false", "off", "no"):
        return False
    if text in ("1", "true", "on", "yes"):
        return True
    return default


def _float_opt(raw, default, lo, hi):
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return min(hi, max(lo, value))


def room_offsets(env=None) -> dict:
    """Serial → dB. Missing, empty, or unreadable is an empty map."""
    raw = os.environ if env is None else env
    text = str(raw.get("EM_ARBITRATION_ROOM_OFFSETS_DB", "") or "").strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for key, value in data.items():
        try:
            out[str(key)] = float(value)
        except (TypeError, ValueError):
            continue
    return out


def nearest_settings(env=None) -> dict:
    """Options the contest reads. Times are seconds."""
    raw = os.environ if env is None else env
    mode = arbitration_mode(raw)
    return {
        "mode": mode,
        "hold_s": _float_opt(raw.get("EM_ARBITRATION_HOLD_MS"), 350, 0, 2000) / 1000.0,
        "min_wait_s": _float_opt(raw.get("EM_ARBITRATION_MIN_WAIT_MS"), 150, 0, 2000) / 1000.0,
        "cap_s": _float_opt(raw.get("EM_ARBITRATION_CAP_MS"), 600, 1, 5000) / 1000.0,
        "offsets": room_offsets(raw),
        "echo_margin_db": _float_opt(
            raw.get("EM_ECHO_MARGIN_DB"), DEFAULT_ECHO_MARGIN_DB, 0, 40),
        "echo_solo_min_score": _float_opt(
            raw.get("EM_ECHO_SOLO_MIN_SCORE"), DEFAULT_ECHO_SOLO_MIN, 0, 1),
        "min_snr_db": _float_opt(
            raw.get("EM_ARBITRATION_MIN_SNR_DB"), DEFAULT_MIN_SNR_DB, 0, 40),
        "echo_handoff_margin_db": _float_opt(
            raw.get("EM_ECHO_HANDOFF_MARGIN_DB"),
            DEFAULT_ECHO_HANDOFF_MARGIN_DB, 0, 80),
        "echo_override_db": _float_opt(
            raw.get("EM_ECHO_OVERRIDE_DB"),
            DEFAULT_ECHO_OVERRIDE_DB, 0, 80),
        "playback_tail_s": _float_opt(
            raw.get("EM_PLAYBACK_TAIL_MS"),
            DEFAULT_PLAYBACK_TAIL_S * 1000, 0, 5000) / 1000.0,
        "early_snr_gate": _bool_opt(raw.get("EM_ARBITRATION_EARLY_SNR_GATE"), True),
        "early_min_snr_db": _float_opt(
            raw.get("EM_ARBITRATION_EARLY_MIN_SNR_DB"),
            DEFAULT_EARLY_MIN_SNR_DB, 0, 80),
        "takeover": _bool_opt(raw.get("EM_ARBITRATION_TAKEOVER"), True),
        "takeover_max_s": _float_opt(
            raw.get("EM_ARBITRATION_TAKEOVER_MAX_MS"), 250, 0, 2000) / 1000.0,
        "takeover_margin_db": _float_opt(
            raw.get("EM_ARBITRATION_TAKEOVER_MARGIN_DB"),
            DEFAULT_TAKEOVER_MARGIN_DB, 0, 40),
        "same_utterance_s": _float_opt(
            raw.get("EM_ARBITRATION_SAME_UTTERANCE_MS"),
            DEFAULT_SAME_UTTERANCE_MS, 0, 5000) / 1000.0,
        "ha_wake_cooldown": _bool_opt(raw.get("EM_HA_WAKE_COOLDOWN"), True),
        "ha_wake_cooldown_s": _float_opt(
            raw.get("EM_HA_WAKE_COOLDOWN_S"),
            DEFAULT_HA_WAKE_COOLDOWN_S, 0, 10),
        "log_path": str(raw.get("EM_WAKE_ARBITRATION_LOG", DEFAULT_LOG) or ""),
    }


def close_reason_for(heard: float, arrived: float, hold_s: float,
                     min_wait_s: float, cap_s: float | None, close: float,
                     early: bool) -> str:
    """Why the contest stopped waiting: early, hold, min_wait, or cap."""
    if early:
        return "early"
    hold_at = heard + hold_s
    wait_at = arrived + min_wait_s
    if cap_s is not None and cap_s > 0:
        cap_at = arrived + cap_s
        if close <= cap_at + 1e-9 and cap_at <= max(hold_at, wait_at) + 1e-9:
            if abs(close - cap_at) <= 1e-6:
                return "cap"
    if hold_at + 1e-9 >= wait_at:
        return "hold"
    return "min_wait"


def nearest_close(heard: float, arrived: float, hold_s: float,
                   min_wait_s: float, cap_s: float | None) -> float:
    """Loop-clock instant the contest closes.

    max(heard + hold, arrival + min_wait), and never later than arrival + cap.
    """
    close = max(heard + hold_s, arrived + min_wait_s)
    if cap_s is not None and cap_s > 0:
        close = min(close, arrived + cap_s)
    return close


def match_leo_self(vec, centroid, threshold: float = 0.75) -> bool:
    """Cosine match against the leo_self centroid. At or above the bar is Leo.

    A different speaker, a length mismatch, or a zero vector is not a match,
    so a family clip is not rejected.
    """
    if not vec or not centroid or len(vec) != len(centroid):
        return False
    dot = sum(a * b for a, b in zip(vec, centroid))
    na = sum(a * a for a in vec) ** 0.5
    nb = sum(b * b for b in centroid) ** 0.5
    if na == 0.0 or nb == 0.0:
        return False
    return (dot / (na * nb)) >= threshold


def _metric(claim: Claim, use_snr: bool, offsets: dict) -> float:
    base = (claim.level - claim.floor_db) if use_snr else claim.level
    return base + float(offsets.get(claim.device_id, 0.0) or 0.0)


def playback_still_counts(playback_idle_at, wake_at, tail_s: float) -> bool:
    """Whether a barge or speaking flag is still this Dot's own playback.

    No recorded end means the flag stands. An end more than `tail_s` before
    the wake does not: the reply is over, and the flag is late.
    """
    if playback_idle_at is None or wake_at is None:
        return True
    return (wake_at - playback_idle_at) <= tail_s


def _echo_override(claim: Claim, clean_best: float, use_snr: bool,
                   offsets: dict, echo_override_db: float,
                   echo_solo_min_score: float) -> bool:
    """A loud suspect with no playback reference is kept in the contest."""
    if claim.playback_ref is not None:
        return False
    if claim.score is None or claim.score < echo_solo_min_score:
        return False
    return _metric(claim, use_snr, offsets) - clean_best > echo_override_db


def _handoff_ok(claim: Claim, echo: Claim, offsets: dict,
                min_snr_db: float, handoff_margin_db: float) -> bool:
    """A clean claim may take the turn from a louder echo-flagged Dot."""
    snr = _adj_snr(claim, offsets)
    close = (
        echo.level is not None and claim.level is not None
        and abs(claim.level - echo.level) <= handoff_margin_db)
    return (snr is not None and snr >= min_snr_db) or close


def _heard_barge(claim: Claim) -> bool:
    """A barge-in the Dot heard over its own reply, and not the reply itself.

    `_suspect` flags every claim made while playing, which is every barge-in.
    A playback reference is only here when the level sits on it: that is echo.
    """
    return (claim.barge_score is not None and claim.playback_ref is None
            and claim.barge_score >= BARGE_TURN_MIN_SCORE)


def _echo_kept(echo: Claim, echo_solo_min_score: float,
               verify_accept) -> tuple:
    """The echo-flagged Dot answers, or the contest is dropped."""
    if _heard_barge(echo):
        return echo, "barge"
    if echo.score is not None and echo.score >= echo_solo_min_score:
        return echo, "echo_score"
    accepted = False
    if verify_accept is not None:
        try:
            accepted = bool(verify_accept(echo.device_id))
        except Exception:
            accepted = False
    if accepted:
        return echo, "echo_verify"
    return None, "echo_no_clean_claim"


def pick_nearest(claims: list, offsets: dict | None = None,
                  echo_margin_db: float = DEFAULT_ECHO_MARGIN_DB,
                  echo_solo_min_score: float = DEFAULT_ECHO_SOLO_MIN,
                  min_snr_db: float = DEFAULT_MIN_SNR_DB,
                  echo_handoff_margin_db: float = DEFAULT_ECHO_HANDOFF_MARGIN_DB,
                  verify_accept=None,
                  echo_override_db: float = DEFAULT_ECHO_OVERRIDE_DB,
                  level_lead_db: float | None = None,
                  ) -> tuple:
    """(winner or None, why) for nearest-Dot arbitration.

    None means nobody answers (`all_echo`, or `echo_no_clean_claim` when a
    louder echo has no clean claim that heard the user). `why` is the log
    reason. `verify_accept(device_id)` is the second-stage checker, already
    finished; a missing result does not answer.
    """
    offsets = offsets or {}
    claims = [c for c in claims if not c.leo_self]
    if not claims:
        return None, "leo_self"
    earliest = min(claims, key=lambda c: (c.heard, c.device_id))
    if any(c.level is None for c in claims):
        return earliest, "fallback:no-level"
    margin = echo_margin_db
    marked = [(c, _suspect(c, margin)) for c in claims]
    eligible = [c for c, suspect in marked if not suspect]
    suspects = [c for c, suspect in marked if suspect]
    if not eligible:
        solo = claims[0] if len(claims) == 1 else None
        if (solo is not None and solo.score is not None
                and solo.score >= echo_solo_min_score):
            return solo, "only"
        barges = [c for c in suspects if _heard_barge(c)]
        if barges:
            use_snr = all(c.floor_db is not None for c in barges)
            return max(barges, key=lambda c: (
                _metric(c, use_snr, offsets), c.barge_score, -c.heard)), "barge"
        return None, "all_echo"
    if len(claims) == 1:
        return eligible[0], "only"
    use_snr = all(c.floor_db is not None for c in claims)
    if eligible and suspects:
        clean_best = max(_metric(c, use_snr, offsets) for c in eligible)
        still = []
        for claim in suspects:
            if _echo_override(claim, clean_best, use_snr, offsets,
                              echo_override_db, echo_solo_min_score):
                eligible.append(claim)
            else:
                still.append(claim)
        suspects = still
    if suspects:
        echo_best = max(suspects, key=lambda c: _metric(c, use_snr, offsets))
        clean_best = max(_metric(c, use_snr, offsets) for c in eligible)
        if _metric(echo_best, use_snr, offsets) >= clean_best:
            eligible = [
                c for c in eligible
                if _handoff_ok(c, echo_best, offsets, min_snr_db,
                               echo_handoff_margin_db)]
            if not eligible:
                return _echo_kept(echo_best, echo_solo_min_score, verify_accept)
    best_adj = max(_metric(c, use_snr, offsets) for c in eligible)
    tied = [c for c in eligible if abs(_metric(c, use_snr, offsets) - best_adj) <= TIE_DB]
    if len(tied) == 1:
        lead = _level_lead(tied[0], eligible, use_snr, level_lead_db, min_snr_db)
        if lead is not None:
            return lead, "level_lead"
        return tied[0], "loudest"
    scores = [c.score for c in tied]
    if all(s is not None for s in scores) and len(set(scores)) > 1:
        winner = max(tied, key=lambda c: (c.score, -c.heard, _neg_serial(c)))
        return winner, "tie:score"
    heards = {c.heard for c in tied}
    if len(heards) > 1:
        winner = min(tied, key=lambda c: (c.heard, c.device_id))
        return winner, "tie:heard"
    winner = min(tied, key=lambda c: c.device_id)
    return winner, "tie:serial"


def _level_lead(best: Claim, eligible: list, use_snr: bool,
                lead_db: float | None, min_snr_db: float):
    """HV-114: a claim far louder than the SNR winner is the nearer Dot.

    SNR picks among rooms with similar noise; a Dot whose speech level leads
    the SNR winner by `lead_db` or more (same gains) is closer even when its
    room is noisier. Only when SNR decided; None keeps `best`.
    """
    if not use_snr or lead_db is None or lead_db <= 0:
        return None
    rivals = [c for c in eligible
              if c is not best and _levels_comparable(c, best)
              and c.level - best.level >= lead_db
              and (_snr(c) is not None and _snr(c) >= min_snr_db)]
    if not rivals:
        return None
    return max(rivals, key=lambda c: (c.level, c.score or 0.0, -c.heard))


def _neg_serial(claim: Claim):
    # max() cannot take a lowest string. Rank by inverted code points.
    return tuple(-ord(ch) for ch in claim.device_id)


def decision_record(contest_id: int, claims: list, winner: str | None,
                    reason: str, opened_heard: float, opened_arrived: float,
                    hold_s: float, min_wait_s: float, cap_s: float | None,
                    decided_at: float, offsets: dict | None = None,
                    echo_margin_db: float = DEFAULT_ECHO_MARGIN_DB,
                    early_exit: bool = False,
                    close_reason: str | None = None) -> dict:
    """One contest, as the JSON line the log stores."""
    offsets = offsets or {}
    use_snr = claims and all(c.level is not None and c.floor_db is not None for c in claims)
    rows = []
    for claim in claims:
        lag = None
        if claim.arrived is not None:
            lag = claim.arrived - claim.heard
        adj = None
        if claim.level is not None:
            adj = _metric(claim, use_snr, offsets)
        rows.append({
            "serial": claim.device_id,
            "room": claim.room,
            "score": claim.score,
            "barge_score": claim.barge_score,
            "level": claim.level,
            "peak": claim.peak,
            "floor": claim.floor_db,
            "snr": _snr(claim),
            "offset": float(offsets.get(claim.device_id, 0.0) or 0.0),
            "adj": adj,
            "heard_at": claim.heard,
            "arrival_lag_s": lag,
            "over_playback": claim.over_playback,
            "suspect_echo": _suspect(claim, echo_margin_db) if claim.level is not None else False,
        })
    return {
        "contest_id": contest_id,
        "claims": rows,
        "winner": winner,
        "reason": reason,
        "window": {
            "hold_s": hold_s,
            "min_wait_s": min_wait_s,
            "cap_s": cap_s,
            "opened_heard": opened_heard,
            "opened_arrived": opened_arrived,
        },
        "decided_at": decided_at,
        "wall_time": time.time(),
        "early_exit": bool(early_exit),
        "close_reason": close_reason,
    }


class HaWakeCooldown:
    """Last Home Assistant pipeline start for each wake phrase.

    A second Dot inside `cooldown_s` waits out the rest. The earlier Dot's
    pipeline is never cancelled or aborted (HV-255): two people in two rooms
    saying the same phrase both get a turn. `enabled` false skips it.
    """

    def __init__(self) -> None:
        self._by_phrase: dict = {}

    def reset(self) -> None:
        self._by_phrase.clear()

    def note_start(self, phrase: str, device_id: str, now: float) -> None:
        """Record a start, keeping another Dot's previous start as `prior`.

        HA's duplicate check counts from that earlier start, so on_duplicate
        waits out what is left of it, not a fresh cooldown from this one.
        """
        if not phrase:
            return
        row = self._by_phrase.get(phrase)
        prior = row["started"] if row is not None and row["device"] != device_id else None
        self._by_phrase[phrase] = {"device": device_id, "started": now, "prior": prior}

    def plan(self, phrase: str, device_id: str, now: float, cooldown_s: float,
             enabled: bool = True) -> dict:
        if not enabled or not phrase or cooldown_s <= 0:
            return {"wait_s": 0.0}
        row = self._by_phrase.get(phrase)
        if row is None or row["device"] == device_id:
            return {"wait_s": 0.0}
        return {"wait_s": max(0.0, cooldown_s - (now - row["started"]))}

    def on_duplicate(self, phrase: str, now: float, cooldown_s: float) -> float:
        """Seconds to wait before retrying a duplicate_wake_up_detected start.

        From another Dot's prior start while that is inside the cooldown;
        otherwise (a same-Dot rapid re-wake) from this start.
        """
        row = self._by_phrase.get(phrase)
        if row is None:
            return 0.0
        prior = row.get("prior")
        if prior is not None and now - prior < cooldown_s:
            return max(0.0, cooldown_s - (now - prior))
        return max(0.0, cooldown_s - (now - row["started"]))


def buffer_allows(qsize: int, maxsize: int, wait_s: float, frame_s: float = 0.08) -> bool:
    """False when the mic queue would fill before the cooldown wait ends."""
    if maxsize <= 0 or wait_s <= 0:
        return True
    incoming = int(wait_s / frame_s) + 1
    return qsize + incoming <= maxsize


ha_cooldown = HaWakeCooldown()


def contest_switches(settings: dict) -> dict:
    """Kwargs contest() reads for the hold gate, the takeover, and nothing else."""
    keys = (
        "early_snr_gate", "early_min_snr_db", "takeover",
        "takeover_max_s", "takeover_margin_db", "echo_override_db",
        "same_utterance_s",
    )
    return {key: settings[key] for key in keys}


def note_pipeline_error(satellite, data: dict) -> None:
    """Home Assistant pipeline error. A duplicate wake is retried once."""
    code = data.get("code", "")
    message = data.get("message", "")
    log.warning(f"[{satellite._log_name}] Pipeline error: {code} — {message}")
    if (code == "duplicate_wake_up_detected"
            and not getattr(satellite, "_duplicate_retried", False)
            and nearest_settings()["ha_wake_cooldown"]):
        satellite._duplicate_retried = True
        satellite._duplicate_retry = True
    satellite._pipeline_error = True
    satellite._ha_audio_closed = True
    satellite._ha_vad_end.set()
    satellite._tts_event.set()
    satellite._tts_abort.set()


def take_ceded(device) -> str:
    """The Dot that took this Dot's won wake before its pipeline started, once.

    Set by em_latewake.revoke; "" when the wake is still this Dot's.
    """
    to = getattr(device, "wake_ceded_to", "") or ""
    if to:
        device.wake_ceded_to = ""
    return to


def _ceded_before_start(device, phrase: str) -> bool:
    """A wake turn only: a button turn (no phrase) is nobody else's."""
    to = take_ceded(device) if phrase else ""
    if to:
        log.info("[%s] reason=late_takeover — %s has the turn, not starting",
                 device.device_id, to)
        device.last_turn_outcome = "ceded"
    return bool(to)


async def guard_ha_start(device, phrase: str, arbiter) -> bool:
    """Wait out HA's per-phrase cooldown, then mark `arbiter`'s pipeline started.

    `arbiter` is the WakeArbiter that contested `phrase`
    (em_multiwake.contested_arbiter; resolved by the caller, as this base
    module may not import em_multiwake).
    Never cancels or aborts any Dot's pipeline (HV-255): the earlier Dot
    keeps its turn and this one starts once the cooldown has passed, handed
    the frames it buffered meanwhile.
    False: the mic queue cannot hold the wait. The turn logs ha_cooldown
    and does not call Home Assistant. Frames already queued stay queued.
    False too when a clearly louder Dot took this wake meanwhile (HV-495);
    no start is recorded, so that Dot has none of ours to wait out.
    """
    settings = nearest_settings()
    if phrase and settings["ha_wake_cooldown"]:
        wait_s = ha_cooldown.plan(
            phrase, device.device_id, time.monotonic(),
            settings["ha_wake_cooldown_s"], True)["wait_s"]
        if wait_s > 0 and not buffer_allows(
                device.voice_queue.qsize(), device.voice_queue.maxsize, wait_s):
            log.info("[%s] reason=ha_cooldown — mic buffer cannot hold %.0fms",
                     device.device_id, wait_s * 1000)
            device.last_turn_outcome = "ha_cooldown"
            return False
        if wait_s > 0:
            log.info("[%s] waiting %.0fms for HA wake cooldown on %r",
                     device.device_id, wait_s * 1000, phrase)
            await asyncio.sleep(wait_s)
    if _ceded_before_start(device, phrase):
        return False
    if phrase and settings["ha_wake_cooldown"]:
        ha_cooldown.note_start(phrase, device.device_id, time.monotonic())
    arbiter.mark_pipeline_started()
    return True


async def after_ha_start(device, satellite, phrase, trace, run_turn,
                         preroll_discard, on_thinking, post_turn_play) -> None:
    """Retry once on duplicate_wake_up_detected, if the mic buffer can hold the wait."""
    if not (phrase and getattr(satellite, "_duplicate_retry", False)):
        return
    settings = nearest_settings()
    delay = ha_cooldown.on_duplicate(
        phrase, time.monotonic(), settings["ha_wake_cooldown_s"])
    if delay > 0 and not buffer_allows(
            device.voice_queue.qsize(), device.voice_queue.maxsize, delay):
        log.info("[%s] reason=ha_cooldown duplicate wake — mic buffer cannot hold %.0fms",
                 device.device_id, delay * 1000)
        device.last_turn_outcome = "ha_cooldown"
        satellite._duplicate_retry = False
        return
    log.info("[%s] reason=ha_cooldown duplicate wake; retrying in %.0fms",
             device.device_id, delay * 1000)
    if delay > 0:
        await asyncio.sleep(delay)
    satellite._duplicate_retry = False
    if _ceded_before_start(device, phrase):
        return
    ha_cooldown.note_start(phrase, device.device_id, time.monotonic())
    await run_turn(
        device=device, preroll_discard=preroll_discard,
        on_thinking=on_thinking, post_turn_play=post_turn_play,
        trace=trace, wake_word_phrase=phrase)


def append_decision(record: dict, path: str | None) -> None:
    """Log one decision. The file write is skipped when its directory is absent."""
    line = json.dumps(record, separators=(",", ":"), default=str)
    log.info("wake-arbitration %s", line)
    if not path:
        return
    try:
        parent = os.path.dirname(path)
        if parent and not os.path.isdir(parent):
            return
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        warn_unwritten(log, "wake-arbitration", path, exc)


# HV-114: one warning per log file per this many seconds, not one per wake.
UNWRITTEN_WARN_EVERY_S = 600.0
_unwritten_warned: dict = {}


def warn_unwritten(logger, what: str, path: str, exc: BaseException,
                   now: float | None = None) -> bool:
    """Warn that a JSONL log was not written: the exception class and errno
    (EROFS: /share mapped read-only; EACCES: the container user), never its
    text. Rate-limited per path; True when a warning was emitted."""
    now = time.monotonic() if now is None else now
    last = _unwritten_warned.get(path)
    if last is not None and now - last < UNWRITTEN_WARN_EVERY_S:
        return False
    _unwritten_warned[path] = now
    code = getattr(exc, "errno", None)
    name = errno.errorcode.get(code, "") if isinstance(code, int) else ""
    logger.warning(
        "%s log was not written: %s errno=%s%s (next warning in %.0fs at most)",
        what, type(exc).__name__, code, f" ({name})" if name else "",
        UNWRITTEN_WARN_EVERY_S)
    return True


class WakeArbiter:
    """
    Tracks the in-flight claim on the current utterance.

    Deliberately tiny and synchronous: claim() decides with no await, so
    the winner's turn starts on the same event-loop tick as its wake
    detection — that is the whole point of the redesign.
    """

    def __init__(self) -> None:
        self._winner: str | None = None
        self._heard_at: float = 0.0
        # The open contest, if a held claim is waiting: the heard time that
        # opened it, the Claims so far, and the future every claimant awaits.
        self._contest: tuple[float, list, asyncio.Future] | None = None
        # Why the last contest went the way it did, for the caller's log.
        self.last_why: str = ""
        # Claims the last contest decided among. Empty until one is held.
        self.last_entries: list = []
        # Nearest-Dot answer for the last contest, even when legacy decided.
        self.last_nearest: tuple | None = None
        self.last_record: dict | None = None
        self._seq: int = 0
        self._close_meta = {"early_exit": False, "close_reason": None}
        self._takeover_until = 0.0
        self._takeover_event: asyncio.Event | None = None
        self._takeover_claim: Claim | None = None
        self._granted_claim: Claim | None = None
        self._first_heard = 0.0
        self._pipeline_started = False
        self._takeover_on = False
        self._takeover_margin = DEFAULT_TAKEOVER_MARGIN_DB
        self._takeover_cap: float | None = None
        self._takeover_offsets: dict = {}
        self._takeover_echo_margin = DEFAULT_ECHO_MARGIN_DB
        self._takeover_log: str | None = None
        # HV-495: when the turn was granted, and every claim made for it.
        self._granted_at = 0.0
        self._utterance: list = []
        # Late louder claims whose wake check has not answered yet, each with
        # the future that resolves when it has.
        self._confirming: list[tuple[Claim, asyncio.Future]] = []

    def claim(self, device_id: str, window_s: float,
              heard_at: float | None = None, slack_s: float = 0.0) -> str:
        """
        Try to claim the current utterance. Returns the winning device_id
        — equal to device_id if this device won and should answer, or
        another device's id if this detection is a duplicate to discard.

        `heard_at` is when this claim's audio was captured, in the event
        loop's clock (em_listen.heard_at); None means now. `slack_s` extends
        how long the winning claim is held, to cover claims still in flight.

        Returns immediately; there is no waiting on either path.
        """
        now = asyncio.get_running_loop().time()
        heard = now if heard_at is None else min(heard_at, now)
        held = (
            self._winner is not None
            and self._winner != device_id
            and abs(heard - self._heard_at) < window_s
            and now - self._heard_at < window_s + max(0.0, slack_s)
        )
        if held:
            return self._winner
        # Either nothing is claimed, the claim has expired, this was heard
        # outside the window (a separate utterance), or this is the same
        # device waking again (a genuinely new utterance in the room that
        # already answered). Re-arm from this claim.
        self._winner = device_id
        self._heard_at = heard
        self._granted_claim = None
        return device_id

    async def contest(self, device_id: str, window_s: float,
                      heard_at: float | None = None, slack_s: float = 0.0,
                      hold_s: float = 0.0, level: float | None = None,
                      gains: tuple | None = None, over_playback: bool = False,
                      score: float | None = None,
                      floor_db: float | None = None,
                      early_s: float | None = None,
                      mode: str = "legacy",
                      min_wait_s: float = 0.0,
                      cap_s: float | None = None,
                      peak: float | None = None,
                      playback_ref: float | None = None,
                      external_playing: bool = False,
                      offsets: dict | None = None,
                      echo_margin_db: float = DEFAULT_ECHO_MARGIN_DB,
                      echo_solo_min_score: float = DEFAULT_ECHO_SOLO_MIN,
                      min_snr_db: float = DEFAULT_MIN_SNR_DB,
                      echo_handoff_margin_db: float = DEFAULT_ECHO_HANDOFF_MARGIN_DB,
                      echo_override_db: float = DEFAULT_ECHO_OVERRIDE_DB,
                      verify_accept=None,
                      log_path: str | None = None,
                      room: str = "",
                      leo_self: bool = False, barge_score: float | None = None,
                      early_snr_gate: bool = True,
                      early_min_snr_db: float = DEFAULT_EARLY_MIN_SNR_DB,
                      takeover: bool = True,
                      takeover_max_s: float = DEFAULT_TAKEOVER_MAX_S,
                      takeover_margin_db: float = DEFAULT_TAKEOVER_MARGIN_DB,
                      same_utterance_s: float = 0.0, revoke=None,
                      confirm=None) -> str:
        """
        claim(), held so that every Echo that heard the utterance is counted
        and `pick()` chooses the loudest, or failing a usable level the one
        that HEARD it first. See the module docstring.

        Waits until `hold_s` after the first claim of the utterance was heard
        (less any time it already spent getting here), then returns the
        winner to every claimant. A claim arriving after the decision meets
        the granted winner exactly as in claim(). `hold_s <= 0` does not wait.

        `early_s` ends that wait once it has passed with only one claim.
        None and `early_s <= 0` keep the full hold, which is what every
        existing caller does. A second claim before the early mark keeps
        the hold open until `hold_s`, so a louder Echo still inside the
        old window can join. `early_s` is never waited past `hold_s`.

        `confirm()` is awaited before this claim stops a turn already granted:
        False when its own wake check refuses it. The claimant is then
        returned as its own winner, for the caller to reject as usual, and
        the earlier turn is untouched. `revoke`: see `_after_grant`.
        """
        if hold_s <= 0:
            return self.claim(device_id, window_s, heard_at, slack_s)
        loop = asyncio.get_running_loop()
        now = loop.time()
        heard = now if heard_at is None else min(heard_at, now)

        fresh = Claim(
            heard, device_id, level, gains, over_playback, score, floor_db,
            peak, now, playback_ref, external_playing, room, leo_self, barge_score)
        won = await self._decided_already(
            fresh, window_s, slack_s, mode, offsets, echo_margin_db, log_path,
            cap_s, takeover_margin_db, takeover, same_utterance_s, revoke, confirm)
        if won is not None:
            return won

        entries = [fresh]
        decided: asyncio.Future = loop.create_future()
        self._contest = (heard, entries, decided)
        try:
            # None and <= 0 are the full hold. A positive early mark grants
            # a lone claim then; a second claim already in `entries` keeps
            # the rest of the hold open for anyone else inside the window.
            if mode == "nearest":
                await self._wait_nearest(
                    heard, now, hold_s, min_wait_s, cap_s, early_s, entries, loop,
                    early_snr_gate, early_min_snr_db, offsets, echo_margin_db)
            else:
                limit = hold_s
                if early_s is not None and early_s > 0:
                    limit = min(early_s, hold_s)
                await asyncio.sleep(max(0.0, heard + limit - now))
                if limit < hold_s and len(entries) >= 2:
                    await asyncio.sleep(max(0.0, heard + hold_s - loop.time()))
        finally:
            legacy_won, legacy_why = pick(entries)
            near_won, near_why = pick_nearest(
                entries, offsets, echo_margin_db, echo_solo_min_score,
                min_snr_db, echo_handoff_margin_db, verify_accept,
                echo_override_db,
                level_lead_db=takeover_margin_db if takeover else None)
            if mode == "nearest":
                won, self.last_why = near_won, near_why
            else:
                won, self.last_why = legacy_won, legacy_why
            near_id = None if near_won is None else near_won.device_id
            self.last_nearest = (near_id, near_why)
            self.last_entries = list(entries)
            if won is None:
                winner = ""
            else:
                winner = won.device_id
            hook = score_hook
            if hook is not None and mode != "nearest":
                try:
                    alt = hook(self.last_entries, winner)
                except Exception:
                    alt = None
                if alt:
                    winner = alt
            if self._contest is not None and self._contest[2] is decided:
                self._contest = None
            if won is None or not winner:
                self._winner, self._heard_at = None, 0.0
            else:
                self._winner, self._heard_at = winner, won.heard
            self._granted_claim = won
            self._granted_at, self._utterance = loop.time(), list(entries)
            self._seq += 1
            if mode in ("nearest", "shadow"):
                why = near_why if mode == "nearest" else (
                    f"shadow:{near_why};legacy:{legacy_why}")
                record = decision_record(
                    self._seq, self.last_entries,
                    winner if mode == "nearest" else near_id,
                    why, heard, now, hold_s, min_wait_s, cap_s, loop.time(),
                    offsets, echo_margin_db,
                    early_exit=self._close_meta.get("early_exit", False),
                    close_reason=self._close_meta.get("close_reason"))
                if mode == "shadow":
                    record["applied_winner"] = winner
                    record["applied_reason"] = legacy_why
                self.last_record = record
                append_decision(record, log_path)
            if (mode == "nearest" and takeover and takeover_max_s > 0
                    and winner and won is not None):
                self._arm_takeover(
                    loop.time() + takeover_max_s, won, cap_s, offsets,
                    echo_margin_db, takeover_margin_db, log_path, heard)
                await self._takeover_window()
                if self._takeover_claim is not None:
                    winner = self._takeover_claim.device_id
                    self._winner = winner
                    self._heard_at = self._takeover_claim.heard
                    self.last_why = "takeover"
            if not decided.done():
                decided.set_result(winner)
        return winner

    def _arm_takeover(self, until, won, cap_s, offsets, echo_margin_db,
                      margin, log_path, first_heard) -> None:
        self._takeover_on = True
        self._takeover_until = until
        self._takeover_claim = None
        self._granted_claim = won
        self._takeover_cap = cap_s
        self._takeover_offsets = offsets or {}
        self._takeover_echo_margin = echo_margin_db
        self._takeover_margin = margin
        self._takeover_log = log_path
        self._first_heard = first_heard
        self._pipeline_started = False
        self._takeover_event = asyncio.Event()

    async def _takeover_window(self) -> None:
        """Hold the grant until a clearer claim, the pipeline, or the cap."""
        event = self._takeover_event
        if event is None:
            return
        loop = asyncio.get_running_loop()
        timeout = max(0.0, self._takeover_until - loop.time())
        try:
            await asyncio.wait_for(event.wait(), timeout)
        except asyncio.TimeoutError:
            pass
        self._takeover_event = None
        self._takeover_on = False

    def mark_pipeline_started(self) -> None:
        """The winner's Home Assistant pipeline has started. Late claims stay losers."""
        self._pipeline_started = True
        event = self._takeover_event
        if event is not None and not event.is_set():
            event.set()

    async def _decided_already(self, fresh: Claim, window_s: float, slack_s: float,
                               mode: str, offsets, echo_margin_db: float,
                               log_path, cap_s, margin: float, takeover: bool,
                               same_s: float, revoke, confirm) -> str | None:
        """Who has the wake `fresh` belongs to, by an open contest, a grant, or
        a louder claim at its wake check. None: `fresh` opens its own contest."""
        while True:
            if self._contest is not None:
                opened, entries, decided = self._contest
                if (abs(fresh.heard - opened) < window_s
                        or self._joins(fresh, entries, mode, same_s,
                                       offsets or {}, margin, echo_margin_db)):
                    entries.append(fresh)
                    return await asyncio.shield(decided)
            # No contest to join. A granted winner still holds this utterance.
            won = await self._after_grant(
                fresh, window_s, slack_s, mode, offsets, echo_margin_db, log_path,
                cap_s, margin, takeover, same_s, revoke, confirm)
            if won is _RETRY:
                confirm = None  # it passed; decide again against what is granted now
                continue
            if won is not None:
                return won
            waiting = self._copy_of_confirming(
                fresh, mode, same_s, offsets or {}, margin, echo_margin_db)
            if waiting is None:
                return None
            await asyncio.shield(waiting)

    async def _after_grant(self, fresh: Claim, window_s: float, slack_s: float,
                           mode: str, offsets, echo_margin_db: float,
                           log_path: str | None, cap_s: float | None, margin: float,
                           takeover: bool, same_s: float, revoke, confirm=None):
        """Who has the turn `fresh` is a copy of; None when it is not a copy.

        Suspends only in `confirm()`. _RETRY: it accepted, and the grant
        changed meanwhile.
        `same_s` is contest()'s `same_utterance_s`, the arrival window (0 is
        off). `revoke(winner, to)` stops the earlier winner's turn and returns
        what it stopped, or "" when that turn has begun its reply.
        """
        held = (self._winner is not None and self._winner != fresh.device_id
                and abs(fresh.heard - self._heard_at) < window_s
                and fresh.arrived - self._heard_at < window_s + max(0.0, slack_s))
        same = self._same_utterance(fresh, mode, same_s, offsets or {}, margin)
        if not held and not same:
            return None
        return await self._late_claim(
            fresh, window_s, mode, offsets, echo_margin_db, log_path, cap_s,
            margin, held,
            same and takeover and _heard_near(fresh, self._granted_claim),
            revoke, confirm)

    @staticmethod
    def _joins(fresh: Claim, entries: list, mode: str, same_s: float,
               offsets: dict, margin: float, echo_margin_db: float) -> bool:
        """Another Dot's copy, by arrival, of the contest still open (HV-495)."""
        if not (mode == "nearest" and same_s > 0 and fresh.barge_score is None
                and fresh.arrived - entries[0].arrived <= same_s
                and all(c.device_id != fresh.device_id and c.barge_score is None
                        for c in entries)):
            return False
        leader = pick_nearest(entries, offsets, echo_margin_db)[0] or entries[0]
        return _copy_of(fresh, leader, offsets, margin)

    def _same_utterance(self, fresh: Claim, mode: str, same_s: float,
                        offsets: dict, margin: float) -> bool:
        """Another Dot's copy, by arrival, of the turn just granted (HV-495)."""
        granted = self._granted_claim
        return (mode == "nearest" and same_s > 0 and fresh.barge_score is None
                and self._contest is None
                and granted is not None and granted.barge_score is None
                and granted.device_id == self._winner
                and granted.device_id != fresh.device_id
                and fresh.arrived - self._granted_at <= same_s
                and _copy_of(fresh, granted, offsets, margin))

    def _copy_of_confirming(self, fresh: Claim, mode: str, same_s: float,
                            offsets: dict, margin: float,
                            echo_margin_db: float) -> asyncio.Future | None:
        """What to wait for before `fresh` may open a contest of its own.

        It is a copy of a louder claim still at its wake check: that claim
        would silence it if accepted, and leaves it its own turn if not.
        """
        if mode != "nearest" or same_s <= 0 or fresh.barge_score is not None:
            return None
        for claim, answered in self._confirming:
            if (claim.device_id != fresh.device_id
                    and fresh.arrived - claim.arrived <= same_s
                    and _copy_of(fresh, claim, offsets, margin)
                    and not late_takeover_basis(
                        fresh, claim, [], offsets, margin, echo_margin_db)):
                return answered
        return None

    async def _confirmed(self, fresh: Claim, confirm) -> bool:
        answered = asyncio.get_running_loop().create_future()
        entry = (fresh, answered)
        self._confirming.append(entry)
        try:
            return bool(await confirm())
        finally:
            self._confirming.remove(entry)
            answered.set_result(None)

    async def _late_claim(self, fresh: Claim, window_s: float, mode: str,
                          offsets, echo_margin_db: float, log_path: str | None,
                          cap_s: float | None, margin: float, held: bool = True,
                          may_revoke: bool = False, revoke=None, confirm=None):
        """A claim after the grant. A much clearer one can still take the turn.

        None: clearly louder, heard outside the window, and the winner is
        already replying. It gets its own contest, as before HV-495: that
        reply is never cut, and a louder claim is never swallowed.
        """
        target = self._granted_claim
        others, self._utterance = self._utterance, [*self._utterance, fresh]
        basis = self._accept_takeover(
            fresh, cap_s, window_s, margin, offsets, echo_margin_db)
        reason, stopped, since = "takeover", "before_grant", 0.0
        decided_at = fresh.arrived or fresh.heard
        if not basis and may_revoke:
            basis = late_takeover_basis(
                fresh, target, others, offsets or {}, margin, echo_margin_db)
            if basis:
                reason = "late_takeover"
                since = fresh.arrived - self._granted_at
                if confirm is not None:
                    # The earlier turn carries on meanwhile. Its Dot may be
                    # the only one the wake check would accept.
                    accepted = await self._confirmed(fresh, confirm)
                    decided_at = asyncio.get_running_loop().time()
                    if not accepted:
                        self._utterance = [c for c in self._utterance if c is not fresh]
                        self._log_late(fresh, window_s, mode, offsets, echo_margin_db,
                                       log_path, "late_rejected", decided_at)
                        self.last_why = "late_rejected"
                        return fresh.device_id
                    if self._granted_claim is not target:
                        granted = self._granted_claim
                        if (granted is None or granted.device_id == target.device_id
                                or _heard_near(fresh, granted)):
                            # Released, woken again, or one more copy of these
                            # words: decide against what is granted now.
                            return _RETRY
                        # Another request was granted meanwhile, and keeps its
                        # turn. `target` still holds the one `fresh` takes.
                        stopped = revoke(target.device_id, fresh.device_id) if revoke else ""
                        self._log_takeover(
                            fresh, target, reason, basis, decided_at, offsets,
                            echo_margin_db, log_path, cap_s, stopped, since)
                        return fresh.device_id
                event = self._takeover_event
                # While the grant is still held nobody has been told: the
                # event below hands it over and there is no turn to stop.
                if event is None or event.is_set():
                    stopped = revoke(self._winner, fresh.device_id) if revoke else ""
                if not stopped:
                    self._log_late(fresh, window_s, mode, offsets, echo_margin_db,
                                   log_path, "late_reply_started", decided_at)
                    return self._winner if held else None
        if basis:
            self._log_takeover(
                fresh, target, reason, basis, decided_at, offsets,
                echo_margin_db, log_path, cap_s, stopped, since)
            self._takeover_claim = fresh
            self._winner = fresh.device_id
            self._heard_at = fresh.heard
            self._granted_claim, self._granted_at = fresh, decided_at
            event = self._takeover_event
            if event is not None and not event.is_set():
                event.set()
            return fresh.device_id
        if mode in ("nearest", "shadow"):
            self._log_late(fresh, window_s, mode, offsets, echo_margin_db, log_path,
                           "late_loser" if held else "late_far_copy")
        return self._winner

    def _log_takeover(self, fresh: Claim, target: Claim, reason: str, basis: str,
                      decided_at: float, offsets, echo_margin_db: float,
                      log_path: str | None, cap_s: float | None,
                      stopped: str, since: float) -> None:
        self._seq += 1
        arrived = fresh.arrived or fresh.heard
        record = decision_record(
            self._seq, [target, fresh], fresh.device_id, reason,
            self._first_heard, arrived, 0.0, 0.0, cap_s, decided_at,
            offsets, echo_margin_db, early_exit=False, close_reason=reason)
        for key in ("replaced", "takeover_from", "ceded"):
            record[key] = target.device_id
        record["takeover_basis"] = basis
        if reason == "late_takeover":
            record["stopped"] = stopped
            record["since_grant_s"] = since
        self.last_record = record
        self.last_why = reason
        append_decision(record, log_path or self._takeover_log)

    def _accept_takeover(self, fresh: Claim, cap_s, window_s, margin,
                         offsets, echo_margin_db) -> str | None:
        """The takeover basis (`snr`, `level`, `score`), or None to keep the grant."""
        if not self._takeover_on or self._pipeline_started:
            return None
        if self._takeover_event is None or self._takeover_event.is_set():
            return None
        span = cap_s if cap_s is not None else window_s
        if abs(fresh.heard - self._first_heard) > span:
            return None
        if _suspect(fresh, echo_margin_db) or fresh.leo_self:
            return None
        granted = self._granted_claim
        if granted is None:
            return None
        return takeover_basis(fresh, granted, offsets or {}, margin)

    async def _wait_nearest(self, heard, now, hold_s, min_wait_s, cap_s,
                            early_s, entries, loop, early_snr_gate,
                            early_min_snr_db, offsets, echo_margin_db) -> None:
        """A lone claim leaves early only when it is clearly the near one.

        The early mark is heard + early_s. Below early_min_snr_db, or when
        the claim is an echo, the contest waits until `close`.
        """
        lag = now - heard
        close = nearest_close(heard, now, hold_s, min_wait_s, cap_s)
        lone = entries[0]
        snr = _adj_snr(lone, offsets or {})
        suspect = _suspect(lone, echo_margin_db) if lone.level is not None else False
        confident = (
            (not early_snr_gate)
            or (snr is not None and snr >= early_min_snr_db and not suspect))
        if early_s is not None and early_s > 0 and lag < EARLY_LAG_S and confident:
            if early_snr_gate:
                early_at = heard + early_s
            else:
                # Gate off: the 2.26.9 exit, measured from arrival.
                early_at = now + early_s
            early_at = min(early_at, close)
            await asyncio.sleep(max(0.0, early_at - loop.time()))
            if len(entries) < 2:
                self._close_meta = {"early_exit": True, "close_reason": "early"}
                return
        await asyncio.sleep(max(0.0, close - loop.time()))
        self._close_meta = {
            "early_exit": False,
            "close_reason": close_reason_for(
                heard, now, hold_s, min_wait_s, cap_s, close, False),
        }

    def _log_late(self, claim: Claim, window_s: float, mode: str,
                  offsets, echo_margin_db: float, log_path: str | None,
                  reason: str = "late_loser", decided_at: float | None = None) -> None:
        self._seq += 1
        record = decision_record(
            self._seq, [claim], self._winner, reason,
            self._heard_at, claim.arrived or claim.heard,
            0.0, 0.0, None, decided_at or claim.arrived or claim.heard,
            offsets, echo_margin_db)
        record["window_s"] = window_s
        record["mode"] = mode
        granted = self._granted_claim
        if reason != "late_loser" and granted is not None:
            record["against"] = {
                "serial": granted.device_id, "level": granted.level,
                "snr": _snr(granted)}
            record["since_grant_s"] = claim.arrived - self._granted_at
        self.last_record = record
        append_decision(record, log_path)

    def release(self, device_id: str) -> None:
        """
        Drop a claim once its turn is over, so an immediate follow-up from
        another device isn't suppressed by a stale window. Ignores calls
        from a device that doesn't hold the claim.
        """
        if self._winner == device_id:
            self._winner = None
            self._heard_at = 0.0
            self._granted_claim = None
