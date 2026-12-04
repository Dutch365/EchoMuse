"""
HV-63: the wake check for a personal phrase fails closed; Hey Leo's does not
change.

Contract (home-voice-hub, same text both repos): the POST adds `model`,
`phrase` (lowercase or "") and `personal` ("1"/"0"); the answer adds
`phrase`, `personal`, `person`, `person_score`, `person_margin`, `person_ok`,
`why`. A personal phrase is accepted only on accept AND person_ok. Its
timeout is WAKE_VERIFY_PERSONAL_TIMEOUT_MS (1500, 300-2500), and a timeout,
an error or a bad body rejects it whatever WAKE_VERIFY_ON_ERROR says. No URL
rejects it too. Hey Leo keeps WAKE_VERIFY_TIMEOUT_MS and WAKE_VERIFY_ON_ERROR.
"""

import asyncio

import aiohttp
import pytest

import em_wakeverify as V
from em_wakeverify import Settings

URL = "http://checker.local/wake"
CLIP = b"\x01\x00" * 800
ACCEPTED = {"accept": True, "phrase": "hey princess mermaid", "personal": True,
            "person": "caycay", "person_score": 0.81, "person_margin": 0.09,
            "person_ok": True, "why": "person_ok"}


def run(coro):
    return asyncio.run(coro)


def cfg(**kw):
    base = dict(url=URL, timeout_s=0.3, on_error="accept", personal_timeout_s=1.5)
    base.update(kw)
    return Settings(**base)


def poster(answer, seen=None):
    async def post(url, payload, timeout_s):
        if seen is not None:
            seen.append((payload, timeout_s))
        if isinstance(answer, type) and issubclass(answer, BaseException):
            raise answer()
        if isinstance(answer, tuple):
            return answer
        return 200, answer
    return post


def personal(post, c=None, pcm=CLIP):
    return run(V.check(c or cfg(), device_id="girls_room", score=0.8, rms=0.01, pcm=pcm,
                       post=post, model="hey_princess_mermaid",
                       phrase="hey princess mermaid", personal=True))


# ── Settings ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,want", [
    (None, 1.5), ("", 1.5), ("nope", 1.5), ("1200", 1.2),
    ("100", 0.3), ("300", 0.3), ("2500", 2.5), ("9999", 2.5),
])
def test_the_personal_timeout_defaults_and_clamps(raw, want):
    env = {} if raw is None else {"WAKE_VERIFY_PERSONAL_TIMEOUT_MS": raw}
    assert V.parse_settings(env).personal_timeout_s == want


def test_the_house_word_settings_do_not_move():
    s = V.parse_settings({"WAKE_VERIFY_PERSONAL_TIMEOUT_MS": "2000"})
    assert s.timeout_s == 0.3 and s.on_error == "accept"


# ── The payload ──────────────────────────────────────────────────────────────

def test_a_personal_post_names_its_model_phrase_and_personal_one():
    seen = []
    assert personal(poster(ACCEPTED, seen)) is True
    payload, timeout_s = seen[0]
    assert payload["model"] == "hey_princess_mermaid"
    assert payload["phrase"] == "hey princess mermaid"
    assert payload["personal"] == "1"
    assert timeout_s == 1.5
    # The existing fields are unchanged.
    assert {"device_id", "score", "rms", "sample_rate", "audio_wav_b64"} <= set(payload)
    assert payload["audio_wav_b64"]


def test_a_hey_leo_post_says_personal_zero_and_keeps_its_timeout(monkeypatch):
    class Live:
        oww_model = "/app/data/oww_models/hey_leo_v6.onnx"
    monkeypatch.setattr(V.em_state, "devices", {"kitchen": Live()})
    seen = []
    assert run(V.check(cfg(), device_id="kitchen", score=0.9, rms=0.01, pcm=CLIP,
                       post=poster({"accept": True}, seen))) is True
    payload, timeout_s = seen[0]
    assert (payload["model"], payload["phrase"], payload["personal"]) == ("hey_leo_v6", "", "0")
    assert timeout_s == 0.3


# ── Personal: accept only on accept AND person_ok ────────────────────────────

@pytest.mark.parametrize("body", [
    {"accept": True},                                   # no person_ok
    {"accept": True, "person_ok": False},
    {"accept": True, "person_ok": None},
    {"accept": True, "person_ok": "true"},
    {"accept": True, "person_ok": 1},
    {"accept": False, "person_ok": True},
    {**ACCEPTED, "accept": False},
])
def test_anything_but_accept_and_person_ok_rejects(body):
    assert personal(poster(body)) is False


@pytest.mark.parametrize("answer", [
    asyncio.TimeoutError, aiohttp.ClientError, RuntimeError,
    (500, {"accept": True, "person_ok": True}), (404, None),
    (200, None), (200, {"accept": "true", "person_ok": True}), (200, {}),
])
@pytest.mark.parametrize("on_error", ["accept", "reject"])
def test_every_failure_rejects_a_personal_phrase_whatever_the_policy(answer, on_error):
    assert personal(poster(answer), cfg(on_error=on_error)) is False


def test_no_checker_rejects_a_personal_phrase_and_posts_nothing():
    async def post(*a):
        raise AssertionError("no URL: nothing may be posted")
    assert personal(post, cfg(url="")) is False


def test_no_clip_rejects_a_personal_phrase_and_posts_nothing():
    async def post(*a):
        raise AssertionError("nothing to identify the speaker on")
    assert personal(post, pcm=b"") is False


def test_the_answers_fields_are_kept_for_the_log():
    personal(poster(ACCEPTED))
    d = V.last_decision["girls_room"]
    assert d == {"phrase": "hey princess mermaid", "personal": True, "person": "caycay",
                 "person_score": 0.81, "person_margin": 0.09, "person_ok": True,
                 "why": "person_ok", "lock_rule": None}
    # HV-80: the Dell's lock_rule is kept for the log when it sends one.
    assert V.decision({**ACCEPTED, "lock_rule": "margin"})["lock_rule"] == "margin"
    assert V.decision({"person_score": True, "person": 3, "personal": "yes"}) == {
        k: None for k in V.DECISION_FIELDS}


def test_a_personal_accept_is_an_explicit_accept():
    gen = V._bump("girls_room")
    run(V.check(cfg(), device_id="girls_room", score=0.8, rms=0.01, pcm=CLIP,
                post=poster(ACCEPTED), gen=gen, model="hey_princess_mermaid",
                phrase="hey princess mermaid", personal=True))
    assert V.accepted("girls_room")
    gen = V._bump("girls_room")
    run(V.check(cfg(), device_id="girls_room", score=0.8, rms=0.01, pcm=CLIP,
                post=poster({"accept": True}), gen=gen, personal=True))
    assert not V.accepted("girls_room")


# ── begin / finish ───────────────────────────────────────────────────────────

def test_begin_never_returns_none_for_a_personal_phrase():
    async def go():
        no_url = V.begin(device_id="a", score=0.8, rms=0.0, pcm=CLIP, streaming=False,
                         has_session=True, device_clip=True, cfg=cfg(url=""), personal=True)
        no_clip = V.begin(device_id="b", score=0.8, rms=0.0, pcm=b"", streaming=False,
                          has_session=True, device_clip=False, cfg=cfg(), personal=True,
                          post=poster(ACCEPTED))
        return (no_url is not None, no_clip is not None,
                await V.finish(no_url), await V.finish(no_clip))
    assert run(go()) == (True, True, False, False)


def test_hey_leo_begin_is_unchanged():
    async def go():
        off = V.begin(device_id="a", score=0.8, rms=0.0, pcm=CLIP, streaming=False,
                      has_session=True, device_clip=True, cfg=cfg(url=""))
        no_clip = V.begin(device_id="b", score=0.8, rms=0.0, pcm=b"", streaming=False,
                          has_session=True, device_clip=False, cfg=cfg())
        return off, no_clip, await V.finish(off)
    assert run(go()) == (None, None, True)


def test_hey_leo_still_accepts_on_timeout_under_the_default_policy():
    assert run(V.check(cfg(), device_id="kitchen", score=0.9, rms=0.01, pcm=CLIP,
                       post=poster(asyncio.TimeoutError), model="hey_leo_v6")) is True


def test_a_personal_task_that_raises_finishes_as_a_reject(monkeypatch):
    monkeypatch.setattr(V, "_cached", cfg(on_error="accept"))

    async def go():
        async def boom():
            raise RuntimeError("bug")
        task = asyncio.ensure_future(boom())
        task.em_personal = True
        leo = asyncio.ensure_future(boom())
        return await V.finish(task), await V.finish(leo)
    assert run(go()) == (False, True)
