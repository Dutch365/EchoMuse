"""
em_claims.py — one Echo's claim to a wake, and how two compare
===============================================================

Pure arithmetic em_arbiter decides with: how clearly each Dot heard the
words, whether one lead is enough to take a turn, and whether a late claim is
a copy of a wake already answered (HV-495). No state, no clock, no logging.
"""

from __future__ import annotations

from typing import NamedTuple

# A clean claim takes an echo-flagged louder Dot only at this SNR, or when
# its level is within DEFAULT_ECHO_HANDOFF_MARGIN_DB of that Dot. 0 and a
# very large handoff margin are the 2.26.8 handoff.
DEFAULT_MIN_SNR_DB = 2.0
# HV-114: a claim within this many dB of level AND SNR is "the same loudness";
# a clearly higher wake score then takes the turn. Contest 32/33 (2026-12-11
# 14:49:14): the Kitchen Dot was 7.8 dB louder but 1.9 dB lower SNR (noisier
# room) and an SNR-only comparison handed the turn to the far Dot.
DEFAULT_TAKEOVER_TIE_DB = 1.0
DEFAULT_TAKEOVER_SCORE_LEAD = 0.05
# Heard further than this from the winner, a claim is a copy only when it is
# clearly weaker. Over the whole log to 2027-01-01, 70 of 74 late copies were
# heard within 0.97 s; the other four, 1.18-1.68 s, include separate requests.
LATE_COPY_HEARD_S = 1.0


class Claim(NamedTuple):
    heard: float
    device_id: str
    # em_wakelevel's level for this wake, dBFS; None when the Echo sent none.
    level: float | None = None
    # The gain settings the reading still contains (MICPGA, digital gain).
    gains: tuple | None = None
    # Heard over this Echo's own speaker output.
    over_playback: bool = False
    # Wake score, used only when loudness ties.
    score: float | None = None
    # Noise floor in the same dBFS scale as `level`. SNR is level - floor.
    floor_db: float | None = None
    # Loudest frame in the wake window, dBFS. Logged; pick() does not use it.
    peak: float | None = None
    # When this claim reached the controller, loop clock. None means `heard`.
    arrived: float | None = None
    # This Dot's own playback reference, dBFS. Echo check only.
    playback_ref: float | None = None
    # Another Dot, or a same-room player, was playing.
    external_playing: bool = False
    room: str = ""
    # This Dot's audio matched Leo's own voice. Never the winner.
    leo_self: bool = False
    # Raw wake score of a barge-in, None for an ordinary wake. It has already
    # passed the barge rule: over the barge-in bar on two frames of audio with
    # this Dot's own speaker subtracted.
    barge_score: float | None = None


def _suspect(claim: Claim, margin: float) -> bool:
    """Playing, and the wake level sits on that playback."""
    if claim.level is None:
        return False
    playing = claim.over_playback or claim.external_playing
    if not playing:
        return False
    if claim.playback_ref is None:
        return bool(claim.over_playback or claim.external_playing)
    return abs(claim.level - claim.playback_ref) <= margin


def _adj_snr(claim: Claim, offsets: dict) -> float | None:
    if claim.level is None or claim.floor_db is None:
        return None
    return (claim.level - claim.floor_db) + float(offsets.get(claim.device_id, 0.0) or 0.0)


def _levels_comparable(a: Claim, b: Claim) -> bool:
    if a.level is None or b.level is None:
        return False
    return a.gains is None or b.gains is None or a.gains == b.gains


def _snr(claim: Claim):
    if claim.level is None or claim.floor_db is None:
        return None
    return claim.level - claim.floor_db


def takeover_basis(fresh: Claim, granted: Claim, offsets: dict, margin: float,
                   tie_db: float = DEFAULT_TAKEOVER_TIE_DB,
                   score_lead: float = DEFAULT_TAKEOVER_SCORE_LEAD,
                   min_snr_db: float = DEFAULT_MIN_SNR_DB) -> str | None:
    """Why a late claim for the same utterance beats the granted one, or None.

    `snr`: adjusted SNR leads by `margin`. `level`: speech level leads by
    `margin` at the same gains (and the late claim is above `min_snr_db`).
    `score`: level and SNR both within `tie_db`, wake score higher by
    `score_lead`. Anything else keeps the grant (no flip-flopping on noise).
    """
    late = _adj_snr(fresh, offsets)
    prior = _adj_snr(granted, offsets)
    if late is not None and prior is not None and late - prior >= margin:
        return "snr"
    if _levels_comparable(fresh, granted):
        lead = fresh.level - granted.level
        if lead >= margin and (late is None or late >= min_snr_db):
            return "level"
        if (abs(lead) <= tie_db and late is not None and prior is not None
                and late >= prior - tie_db
                and fresh.score is not None and granted.score is not None
                and fresh.score - granted.score >= score_lead):
            return "score"
    return None


def late_takeover_basis(fresh: Claim, granted: Claim, others: list,
                        offsets: dict, margin: float,
                        echo_margin_db: float) -> str | None:
    """`level` or `snr` when a late copy is clearly the nearer Dot, or None.

    Stricter than takeover_basis, because it can stop a turn already running:
    a score lead is not enough, an SNR lead does not beat a Dot that heard the
    speech louder, and a copy clearly weaker than any other claim for the
    utterance is not the nearest.
    """
    if _suspect(fresh, echo_margin_db) or fresh.leo_self:
        return None
    basis = takeover_basis(fresh, granted, offsets, margin)
    if basis not in ("level", "snr"):
        return None
    if (basis == "snr" and _levels_comparable(fresh, granted)
            and fresh.level < granted.level):
        return None
    for other in others:
        if (other.device_id in (fresh.device_id, granted.device_id)
                or other.leo_self or _suspect(other, echo_margin_db)):
            continue
        if takeover_basis(other, fresh, offsets, margin) in ("level", "snr"):
            return None
    return basis


def clearly_weaker(fresh: Claim, winner: Claim, offsets: dict,
                   margin: float) -> bool:
    """`fresh` heard the words at least `margin` dB less clearly.

    By SNR when both have one, unless it heard them louder; else by level.
    Nothing comparable is not weaker: a request is never dropped on a guess.
    """
    late, prior = _adj_snr(fresh, offsets), _adj_snr(winner, offsets)
    levels = _levels_comparable(fresh, winner)
    if late is not None and prior is not None:
        return (prior - late >= margin
                and not (levels and fresh.level > winner.level))
    return levels and winner.level - fresh.level >= margin


def _heard_near(fresh: Claim, winner: Claim) -> bool:
    return abs(fresh.heard - winner.heard) <= LATE_COPY_HEARD_S


def _copy_of(fresh: Claim, winner: Claim, offsets: dict, margin: float) -> bool:
    """Heard times and strength allow `fresh` to be `winner`'s words (HV-495)."""
    return (_heard_near(fresh, winner)
            or clearly_weaker(fresh, winner, offsets, margin))
