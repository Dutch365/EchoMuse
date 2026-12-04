"""
HV-80 A1: a personal wake's lead and the rest of its wake word are cut from
the session, so the turn starts in the quiet after "Hey Grok" (or any other
personal phrase) and Home Assistant's VAD has no word to end the turn on.

Fixtures are synthetic, 16 kHz S16, generated here: a -50 dBFS floor, a
"Hey G" burst in the lead, the crossing at the end of the 4th frame, a 300 ms
"rok" burst after it, then:

  (a) 600 ms quiet, then "turn on"
  (b) run-on: a 60 ms dip to -45 dBFS, then "what"
  (c) no gap for 900 ms
  (d) run-on with a short gap: 40 ms dip to -45 dBFS, "turn", 150 ms quiet, "on"

`HV80_REAL_CLIPS` (a directory of real 16 kHz mono WAVs, e.g. the Garage
pool) runs the trim over each; skipped when unset.
"""

import os
import wave
from pathlib import Path

import numpy as np
import pytest

import em_listen as L
import em_multiwake as M

SR = 16000
FRAME = 1280                       # samples, fw listen.FrameBytes / 2
FLOOR_DBFS = -50.0
RNG_SEED = 80


def _amp(dbfs):
    return 32768.0 * 10 ** (dbfs / 20.0)


class Clip:
    """Builds a signal and remembers where each burst is (in samples)."""

    def __init__(self, seed=RNG_SEED):
        self.rng = np.random.default_rng(seed)
        self.parts = []
        self.marks = {}
        self.n = 0

    def add(self, ms, dbfs, name=None):
        k = ms * SR // 1000
        x = self.rng.standard_normal(k) * _amp(dbfs)
        if name:
            self.marks[name] = (self.n, self.n + k)
        self.parts.append(x)
        self.n += k
        return self

    def quiet(self, ms, name=None):
        return self.add(ms, FLOOR_DBFS, name)

    def pcm(self):
        x = np.concatenate(self.parts)
        pad = (-len(x)) % FRAME
        x = np.concatenate([x, self.rng.standard_normal(pad) * _amp(FLOOR_DBFS)])
        return np.clip(np.round(x), -32768, 32767).astype("<i2")


def _lead(clip):
    """Four lead frames (320 ms) ending at the crossing: 60 ms the firmware
    zeroes, quiet, then "Hey G" up to the crossing."""
    return clip.quiet(60, "pad").quiet(80).add(180, -20, "hey_g")


def _session(post_builder, seed=RNG_SEED):
    c = _lead(Clip(seed))
    c.marks["cross"] = (c.n, c.n)
    c.add(300, -20, "rok")
    post_builder(c)
    x = c.pcm()
    a, b = c.marks["pad"]
    x[a:b] = 0                     # fw Gate.Open pad
    return x, c.marks


def _frames(x):
    raw = x.tobytes()
    return [raw[i:i + FRAME * 2] for i in range(0, len(raw), FRAME * 2)]


def _trim(max_ms=600):
    return L.PersonalTailTrim(L.floor_db(10 ** (FLOOR_DBFS / 20.0)), max_ms)


def _run(x, max_ms=600):
    t = _trim(max_ms)
    out = []
    for f in _frames(x):
        out.extend(t.feed_frames(f))
    return t, out


def _kept(out, x, marks, name):
    """True when burst `name` reaches the turn sample for sample."""
    got = np.frombuffer(b"".join(out), dtype="<i2")
    a, b = marks[name]
    tail = x[a:]
    return len(got) >= len(tail) and np.array_equal(got[len(got) - len(tail):][: b - a], x[a:b])


def _dbfs(samples):
    s = samples.astype(np.float64)
    return 10 * np.log10(max(1e-12, float(np.mean(s * s))) / 32768.0 ** 2)


def _cut_at(t, marks):
    """Absolute sample index of the cut."""
    return marks["cross"][1] + t.dropped_ms * SR // 1000


# ── (a)-(d) ──────────────────────────────────────────────────────────────────

def test_a_quiet_after_the_word_the_session_starts_quiet_and_keeps_turn_on():
    x, marks = _session(lambda c: c.quiet(600, "gap").add(500, -22, "turn_on").quiet(300))
    t, out = _run(x)
    assert t.cut == "quiet"
    assert _cut_at(t, marks) == marks["gap"][0], "cut at the start of the quiet run"
    got = np.frombuffer(b"".join(out), dtype="<i2")
    assert _dbfs(got[: SR // 10]) < FLOOR_DBFS + 6, "the turn starts quiet"
    assert _kept(out, x, marks, "turn_on")


def test_b_run_on_with_a_dip_keeps_what_and_cuts_in_the_dip():
    x, marks = _session(lambda c: c.add(60, -45, "dip").add(400, -22, "what").quiet(300))
    t, out = _run(x)
    assert t.cut == "dip"
    a, b = marks["dip"]
    assert a <= _cut_at(t, marks) < b
    assert _kept(out, x, marks, "what")


def test_c_no_gap_cuts_inside_the_cap():
    x, marks = _session(lambda c: c.add(900, -21, "more").quiet(300))
    t, out = _run(x)
    assert t.cut == "cap"
    assert 0 <= t.dropped_ms <= 600


def test_d_run_on_short_gap_keeps_turn_cutting_in_the_dip_not_the_later_quiet():
    x, marks = _session(lambda c: c.add(40, -45, "dip").add(250, -22, "turn")
                        .quiet(150, "short_quiet").add(250, -22, "on").quiet(300))
    t, out = _run(x)
    a, b = marks["dip"]
    assert a <= _cut_at(t, marks) < b, "the dip before 'turn' is the cut"
    assert not marks["short_quiet"][0] <= _cut_at(t, marks) < marks["short_quiet"][1]
    assert _kept(out, x, marks, "turn")
    assert _kept(out, x, marks, "on")


# ── Lead, switch-off, frame sizes ────────────────────────────────────────────

def _a_session():
    return _session(lambda c: c.quiet(600, "gap").add(500, -22, "turn_on").quiet(300))


def test_the_lead_is_dropped_and_the_crossing_frame_counts_as_lead():
    x, marks = _a_session()
    t, out = _run(x)
    assert t.lead_ms == 4 * 80
    assert marks["cross"][0] == 4 * FRAME, "fixture: the crossing ends frame 4"
    got = np.frombuffer(b"".join(out), dtype="<i2")
    assert len(got) <= len(x) - 4 * FRAME, "nothing at or before the crossing reaches the turn"


def test_max_ms_zero_is_the_input_unchanged():
    x, _ = _a_session()
    t, out = _run(x, max_ms=0)
    assert out == _frames(x)
    assert (t.cut, t.lead_ms, t.dropped_ms) == ("off", 0, 0)


def test_every_frame_keeps_its_size():
    for build in (lambda c: c.quiet(600).add(300, -22).quiet(300),
                  lambda c: c.add(60, -45).add(400, -22).quiet(300),
                  lambda c: c.add(900, -21).quiet(300)):
        x, _ = _session(build)
        _, out = _run(x)
        assert out and all(len(f) == FRAME * 2 for f in out)


def test_a_short_backlog_with_no_pad_never_drops_audio_after_the_crossing_as_lead():
    # Ring cleared < 260 ms before the wake (start < 0): two lead frames, no pad.
    c = Clip().quiet(60).add(100, -20, "hey_g")
    c.marks["cross"] = (c.n, c.n)
    c.add(300, -20, "rok").quiet(600).add(400, -22, "turn_on").quiet(300)
    x = c.pcm()
    assert c.marks["cross"][0] == 2 * FRAME
    assert L.lead_frames(_frames(x)[0]) == 0
    t, out = _run(x)
    assert t.lead_ms == 0
    assert _kept(out, x, c.marks, "turn_on")
    # The cut is measured from the session's start here, and lands in the
    # quiet after "rok", never inside the command.
    assert t.dropped_ms * SR // 1000 <= c.marks["turn_on"][0]


def test_lead_frames_needs_the_firmware_pad():
    assert L.lead_frames(bytes(FRAME * 2)) == 4
    assert L.lead_frames(b"\x01" + bytes(FRAME * 2 - 1)) == 0
    assert L.lead_frames(b"") == 0
    assert L.lead_frames(None) == 0
    assert L.LEAD_PAD_BYTES == 1920, "(4 x 80 - 260) ms of 16 kHz s16, as Gate.Open"


def test_floor_is_twice_the_noise_floor_clamped():
    assert L.floor_db(0.0) == -60.0
    assert L.floor_db(None) == -60.0
    assert L.floor_db("x") == -60.0
    assert L.floor_db(1e-5) == -60.0
    assert L.floor_db(10 ** (-50 / 20)) == pytest.approx(-50 + 6.02, abs=0.01)


# ── The router: one trim for the held backlog and the live frames ────────────

def test_live_frames_share_the_held_backlogs_trim():
    x, _ = _session(lambda c: c.add(60, -45).add(400, -22, "what").quiet(300))
    frames = _frames(x)
    whole = _run(x)[1]

    r = L.SessionRouter()
    for f in frames[:6]:                       # held ahead of the accept
        assert r.frame(9, f, 0.0) == []
    trim = _trim()
    r.set_trim(9, trim)
    out = r.open(9, 0.1)
    for f in frames[6:]:                       # the frame loop's live frames
        out.extend(r.frame(9, f, 0.2))
    assert out == whole
    assert r.trim_of(9) is trim
    r.close(9)
    assert r.trim_of(9) is None, "dropped on close"


def test_a_router_without_a_trim_routes_exactly_as_before():
    x, _ = _a_session()
    frames = _frames(x)
    r = L.SessionRouter()
    for f in frames[:5]:
        r.frame(3, f, 0.0)
    out = r.open(3, 0.1)
    for f in frames[5:]:
        out.extend(r.frame(3, f, 0.2))
    assert out == frames


def test_peek_leaves_held_frames_in_place():
    r = L.SessionRouter()
    r.frame(4, b"a" * 4, 0.0)
    r.frame(4, b"b" * 4, 0.0)
    assert r.peek(4) == [b"a" * 4, b"b" * 4]
    assert r.peek(4) == [b"a" * 4, b"b" * 4]
    assert r.peek(5) == []
    assert r.open(4, 0.1) == [b"a" * 4, b"b" * 4]


def test_a_trim_goes_with_an_expired_or_replaced_session():
    r = L.SessionRouter()
    r.frame(1, b"\x00\x00", 0.0)
    r.set_trim(1, _trim())
    r.frame(2, b"\x00\x00", L.PENDING_MAX_S + 1)
    assert r.trim_of(1) is None
    r.open(2, L.PENDING_MAX_S + 1)
    r.set_trim(2, _trim())
    r.open(3, L.PENDING_MAX_S + 1)
    assert r.trim_of(2) is None


# ── arm_tail_trim: personal only, option-driven ──────────────────────────────

class _Dev:
    def __init__(self):
        self.noise_floor = 10 ** (FLOOR_DBFS / 20.0)
        self.listen_router = L.SessionRouter()


PERSONAL = M.Wake(model="hey_grok", primary=False, personal=True, phrase="hey grok",
                  threshold=0.95)
PRIMARY = M.Wake(model="hey_leo_v6", primary=True, personal=False, phrase="",
                 threshold=None)


def test_arm_tail_trim_is_for_personal_wakes_only(monkeypatch):
    monkeypatch.delenv(M.ENV_TAIL_MAX, raising=False)
    d = _Dev()
    assert M.arm_tail_trim(d, 5, PRIMARY) is None
    assert d.listen_router.trim_of(5) is None
    t = M.arm_tail_trim(d, 5, PERSONAL)
    assert t is d.listen_router.trim_of(5) and t.max_ms == 600


def test_personal_tail_max_ms_zero_arms_nothing(monkeypatch):
    monkeypatch.setenv(M.ENV_TAIL_MAX, "0")
    d = _Dev()
    assert M.arm_tail_trim(d, 5, PERSONAL) is None
    assert d.listen_router.trim_of(5) is None


@pytest.mark.parametrize("raw,want", [(None, 600), ("", 600), ("0", 0), ("900", 900),
                                      ("5000", 1200), ("-3", 0), ("x", 600)])
def test_tail_max_ms_option(raw, want):
    env = {} if raw is None else {M.ENV_TAIL_MAX: raw}
    assert M.tail_max_ms(env) == want


# ── Real clips, when given ───────────────────────────────────────────────────

REAL = os.environ.get("HV80_REAL_CLIPS", "")


@pytest.mark.skipif(not REAL, reason="HV80_REAL_CLIPS not set (Garage pool clips live on HA)")
def test_real_clips_trim_inside_the_cap_and_keep_frame_sizes():
    paths = sorted(Path(REAL).glob("*.wav"))
    assert paths, f"no WAVs in {REAL}"
    for p in paths:
        with wave.open(str(p)) as w:
            assert w.getframerate() == SR and w.getnchannels() == 1 and w.getsampwidth() == 2
            x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
        x = x[: len(x) - len(x) % FRAME]
        t, out = _run(x)
        assert t.cut in ("quiet", "dip", "cap"), p.name
        assert t.dropped_ms <= 600, p.name
        assert all(len(f) == FRAME * 2 for f in out), p.name
