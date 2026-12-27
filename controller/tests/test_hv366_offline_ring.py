"""HV-366: POST /api/internal/led_ring and the orange offline ring.

The ring is a resting ring: it is painted only on a Dot nothing else has a
claim on, and is what a ring clear goes back to while the outage lasts.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from aiohttp import web

import _sources
import em_api
import em_ingressauth
import em_internal_install as gate
import em_listen
import em_offlinering
import em_routes_internal
import em_scenes
import em_shadow
import em_state
import em_timerring
import em_timers

SECRET = "test-install-secret"
INSIDE = "172.30.33.9"
OUTSIDE = "192.0.2.10"
PATH = "/api/internal/led_ring"
OFF = {"pattern": "off"}


class Dot:
    """Device's fields as em_controller.Device.__init__ leaves them."""

    def __init__(self, device_id="DOT-A", capable=True):
        self.device_id = device_id
        self.led_anim_capable = capable
        self.voice_lock = asyncio.Lock()
        self.oww_paused = asyncio.Event()
        self.private_turn_task = None
        self.timer_alarm_task = None
        self.speaker_busy = 0
        self.announce_yield = 0
        self.listening = self.thinking = self.speaking = False
        self.barge_detected = self.muted = False
        self.last_turn_outcome = None
        self.pending_wake = em_shadow.PendingWake()
        self.listen_wakes = asyncio.Queue(maxsize=8)
        self.listen_router = em_listen.SessionRouter()
        self.private_listening = self.wake_word_enabled = True
        self.oww_model = "hey_leo_v6"
        self.led_scene = em_scenes.resolve({})
        self.sent = []
        em_state.devices[device_id] = self

    async def send_led_anim(self, anim):
        em_offlinering.note(self, anim)  # as Device.send_led_anim does
        self.sent.append(anim)


class Request:
    def __init__(self, body=None, *, raw=None, remote=INSIDE, secret=SECRET,
                 ingress=None, path=PATH, method="POST"):
        self.remote, self.method, self.path = remote, method, path
        self.headers = {}
        if secret is not None:
            self.headers[gate.SECRET_HEADER] = secret
        if ingress:
            self.headers["X-Ingress-Path"] = ingress
        self._raw = json.dumps(body) if raw is None else raw
        self.body_read = False

    async def json(self):
        self.body_read = True
        return json.loads(self._raw)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv(gate.SECRET_ENV, SECRET)
    monkeypatch.setattr(em_state, "devices", {})
    monkeypatch.setattr(em_offlinering, "SWEEP_S", 0.02)
    starter = em_timerring._alarm_starter
    em_timerring.set_alarm_starter(None)
    em_timerring.reset()
    em_offlinering.reset()
    yield
    em_offlinering.reset()
    em_timerring.reset()
    em_timerring.set_alarm_starter(starter)


async def post(body=None, **kw):
    resp = await em_routes_internal._post_internal_led_ring(Request(body, **kw))
    return resp.status, json.loads(resp.text)


async def offline(ttl=180):
    status, data = await post({"state": "offline", "ttl_sec": ttl})
    assert status == 200
    return data


async def normal():
    status, data = await post({"state": "normal"})
    assert status == 200
    return data


def orange(anim):
    return em_offlinering._is_orange(anim)


def oranges(dot):
    return [a for a in dot.sent if orange(a)]


def _controller_leds():
    """The real leds_off and _leds_turn_end, without importing em_controller."""
    async def no_tone(_device):
        pass
    ns = {"em_timerring": em_timerring, "em_offlinering": em_offlinering,
          "em_noreply": SimpleNamespace(play=no_tone), "asyncio": asyncio,
          "log": SimpleNamespace(info=lambda *_: None),
          "em_tasks": em_timerring.em_tasks, "Device": object,
          "NO_HA_HOLD_S": 0, "_OUTCOME_ANIM": {"timeout": "error_anim"}}
    for name in ("leds_off", "_leds_turn_end"):
        exec(_sources.def_source(name), ns)
    return ns["leds_off"], ns["_leds_turn_end"]


# ── Gates ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("kw", [
    {"remote": OUTSIDE},
    {"remote": None},
    {"ingress": "/api/hassio_ingress/x"},
    {"remote": em_ingressauth.INGRESS_GATEWAY_IP},
    {"secret": None},
    {"secret": "wrong"},
])
def test_refused_before_the_body_is_read(kw):
    async def main():
        dot = Dot()
        req = Request({"state": "offline"}, **kw)
        resp = await em_routes_internal._post_internal_led_ring(req)
        return resp.status, req.body_read, dot.sent
    assert asyncio.run(main()) == (403, False, [])
    assert not em_offlinering.is_active()


def test_no_configured_secret_disables_it(monkeypatch):
    monkeypatch.setenv(gate.SECRET_ENV, "")
    assert asyncio.run(post({"state": "offline"}))[0] == 404


def test_the_valid_caller_is_accepted():
    async def main():
        Dot()
        return await post({"state": " Offline ", "ttl_sec": 180})
    assert asyncio.run(main()) == (200, {
        "ok": True, "state": "offline", "ttl_sec": 180,
        "painted": 1, "skipped_busy": 0})


def test_ingress_only_admits_the_route_from_the_ha_network_only(monkeypatch):
    monkeypatch.setattr(em_ingressauth, "INGRESS_ONLY", True)

    async def handler(_request):
        return web.Response()

    async def one(**kw):
        try:
            return (await em_api._ingress_only_middleware(Request({}, **kw), handler)).status
        except web.HTTPException as exc:
            return exc.status

    async def main():
        return [await one(), await one(remote=OUTSIDE), await one(method="GET")]
    assert asyncio.run(main()) == [200, 403, 403]


def test_the_route_is_registered():
    app = web.Application()
    em_routes_internal.register(app)
    assert ("POST", PATH) in {(r.method, r.resource.canonical) for r in app.router.routes()}


# ── Validation ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw", [
    "not json", "[]", '"offline"', "{}",
    '{"state": "down"}', '{"state": null}', '{"state": 1}', '{"state": ["offline"]}',
    '{"state": "offline", "ttl_sec": 0}', '{"state": "offline", "ttl_sec": -5}',
    '{"state": "offline", "ttl_sec": "180"}', '{"state": "offline", "ttl_sec": true}',
    '{"state": "offline", "ttl_sec": NaN}', '{"state": "offline", "ttl_sec": Infinity}',
    '{"state": "offline", "ttl_sec": [180]}', '{"state": "normal", "ttl_sec": -1}',
])
def test_bad_bodies_are_400_and_change_nothing(raw):
    async def main():
        dot = Dot()
        return (await post(raw=raw))[0], dot.sent
    assert asyncio.run(main()) == (400, [])
    assert not em_offlinering.is_active()


@pytest.mark.parametrize("given, used", [
    (None, 180), (180, 180), (90.7, 90), (0.5, 5), (1, 5), (99999, 3600), (10**400, 3600)])
def test_ttl_default_and_clamp(given, used):
    async def main():
        body = {"state": "offline"}
        if given is not None:
            body["ttl_sec"] = given
        return (await post(body))[1]["ttl_sec"]
    assert asyncio.run(main()) == used


# ── Painting ─────────────────────────────────────────────────────────────────

def test_the_spec_is_one_existing_firmware_renders():
    async def main():
        dot = Dot()
        await offline(180)
        return dot.sent
    (anim,) = asyncio.run(main())
    # animator.go: "solid" with one colour is the whole ring; ttlSec clears it.
    assert anim == {"pattern": "solid", "colors": [[153, 24, 0]], "ttlSec": 185}


def test_idle_dots_are_painted_and_others_left_alone():
    async def main():
        a, b, old = Dot("A"), Dot("B"), Dot("OLD", capable=False)
        up = await offline()
        down = await normal()
        return a.sent, b.sent, old.sent, up, down
    a, b, old, up, down = asyncio.run(main())
    for sent in (a, b):
        assert len(sent) == 2 and orange(sent[0]) and sent[1] == OFF
    assert old == []
    assert (up["painted"], up["skipped_busy"]) == (2, 0)
    assert (down["painted"], down["cleared"], down["skipped_busy"]) == (0, 2, 0)


def test_one_broken_dot_does_not_stop_the_rest():
    async def main():
        bad, good = Dot("A"), Dot("B")

        async def boom(_anim):
            raise RuntimeError("gone")
        bad.send_led_anim = boom
        return await offline(), good.sent
    data, sent = asyncio.run(main())
    assert data["painted"] == 1 and orange(sent[0])


async def _forever():
    await asyncio.sleep(3600)


def _set(**fields):
    def apply(dot):
        for k, v in fields.items():
            setattr(dot, k, v)
        return lambda: [setattr(dot, k, type(v)()) for k, v in fields.items()]
    return apply


def _lock(dot):
    # Uncontended: acquire() completes without suspending.
    with pytest.raises(StopIteration):
        dot.voice_lock.acquire().send(None)
    return dot.voice_lock.release


def _paused(dot):
    dot.oww_paused.set()
    return dot.oww_paused.clear


def _task(field):
    def apply(dot):
        task = asyncio.ensure_future(_forever())
        setattr(dot, field, task)

        def undo():
            task.cancel()
            setattr(dot, field, None)
        return undo
    return apply


def _countdown(dot):
    em_timerring.start(dot.device_id, 600, 600)
    return lambda: em_timerring.cancel(dot.device_id)


def _pending_wake(dot):
    assert dot.pending_wake.offer(0.9, 0.5, 40)
    return dot.pending_wake.take


def _listen_wake(dot):
    dot.listen_wakes.put_nowait({"session": 7})
    return dot.listen_wakes.get_nowait


def _foreign(anim):
    """A ring with no Device flag behind it."""
    def apply(dot):
        em_offlinering.note(dot, anim)
        return lambda: em_offlinering.note(dot, OFF)
    return apply


BUSY = {
    "listening": _set(listening=True),
    "thinking": _set(thinking=True),
    "speaking": _set(speaking=True),
    "speaker_busy": _set(speaker_busy=1),
    "barge": _set(barge_detected=True),
    "announcement": _set(announce_yield=1),
    "between_phases": _lock,
    "wake_before_the_lock": _paused,
    "private_wake": _task("private_turn_task"),
    "alarm": _task("timer_alarm_task"),
    "pending_wake": _pending_wake,
    "queued_listen_wake": _listen_wake,
    "countdown": _countdown,
    "listening_ring_without_a_flag": _foreign({"pattern": "solid", "colors": [[0, 180, 0]], "ttlSec": 30}),
    "ring_without_a_ttl": _foreign({"pattern": "spin", "colors": [[1, 2, 3]]}),
    "alarm_ring": _foreign(em_timers.TIMER_ANIM),
}


@pytest.mark.parametrize("why", BUSY)
def test_a_busy_dot_is_never_painted_until_it_is_idle(why):
    async def main():
        dot, idle = Dot("A"), Dot("B")
        undo = BUSY[why](dot)
        data = await offline()
        await offline()                 # a refresh
        await asyncio.sleep(0.1)        # and several sweeps
        during = list(dot.sent)
        undo()
        await asyncio.sleep(0.1)
        return data, during, dot.sent, idle.sent
    data, during, after, idle = asyncio.run(main())
    assert (data["painted"], data["skipped_busy"]) == (1, 1)
    assert during == []
    assert len(after) == 1 and orange(after[0])
    assert all(orange(a) for a in idle)


@pytest.mark.parametrize("why", BUSY)
@pytest.mark.parametrize("how", ["normal", "expiry"])
def test_a_busy_dot_is_never_cleared(why, how):
    async def main():
        dot, idle = Dot("A"), Dot("B")
        await offline()
        dot.sent.clear()
        BUSY[why](dot)
        if how == "normal":
            assert (await normal())["skipped_busy"] == 1
        else:
            em_offlinering._deadline = em_offlinering._now() - 1
        await asyncio.sleep(0.1)
        return dot.sent, idle.sent
    sent, idle = asyncio.run(main())
    assert sent == []
    assert idle[-1] == OFF


def test_a_turn_starting_during_the_fleet_paint_is_seen():
    """The busy check is made in the same step as the send."""
    async def main():
        a, b = Dot("A"), Dot("B")
        send = a.send_led_anim

        async def slow(anim):
            b.listening = True
            await send(anim)
        a.send_led_anim = slow
        return await offline(), b.sent
    data, sent = asyncio.run(main())
    assert data["skipped_busy"] == 1 and sent == []


def test_orange_left_under_a_wake_that_never_cleared_goes_dark():
    """A rejected personal wake lights nothing and clears nothing."""
    async def main():
        dot = Dot()
        await offline()
        undo = BUSY["private_wake"](dot)
        await normal()
        undo()
        await asyncio.sleep(0.1)
        return dot.sent, em_offlinering._task.done()
    sent, done = asyncio.run(main())
    assert len(sent) == 2 and sent[-1] == OFF
    assert done, "nothing left to watch"


# ── Mute ─────────────────────────────────────────────────────────────────────

def test_a_muted_dot_is_painted_only_once_unmuted():
    async def main():
        dot = Dot()
        dot.muted = True
        data = await offline()
        leds_off, _ = _controller_leds()
        await leds_off(dot)
        await asyncio.sleep(0.1)
        muted = list(dot.sent)
        dot.muted = False
        await asyncio.sleep(0.1)
        return data, muted, dot.sent
    data, muted, after = asyncio.run(main())
    assert data["skipped_busy"] == 1
    assert muted == [OFF]
    assert orange(after[-1])


def test_orange_from_before_a_mute_does_not_come_back_on_unmute():
    async def main():
        dot = Dot()
        await offline()
        dot.muted = True
        await normal()
        return dot.sent
    assert asyncio.run(main())[-1] == OFF


# ── TTL ──────────────────────────────────────────────────────────────────────

def test_expiry_clears_and_refresh_extends(monkeypatch):
    monkeypatch.setattr(em_offlinering, "MIN_TTL_S", 0)

    async def main():
        dot = Dot()
        await em_offlinering.set_offline(0.2)
        await asyncio.sleep(0.12)
        await em_offlinering.set_offline(0.2)
        first = em_offlinering._task
        await asyncio.sleep(0.12)           # past the first deadline
        held = em_offlinering.is_active(), OFF in dot.sent
        await asyncio.sleep(0.2)
        return held, em_offlinering.is_active(), dot.sent, first.done()
    held, active, sent, done = asyncio.run(main())
    assert held == (True, False)
    assert not active and done
    assert sent[-1] == OFF and sent.count(OFF) == 1


def test_a_refresh_repaints_the_same_solid_frame():
    async def main():
        dot = Dot()
        await offline()
        await asyncio.sleep(0.1)
        between = len(dot.sent)
        await offline()
        return between, dot.sent
    between, sent = asyncio.run(main())
    assert between == 1, "the sweep does not repaint a Dot already orange"
    assert len(sent) == 2 and sent[0] == sent[1]


def test_offline_again_after_normal():
    async def main():
        dot = Dot()
        await offline()
        await normal()
        await offline()
        await asyncio.sleep(0.05)
        return dot.sent, em_offlinering._task.done()
    sent, done = asyncio.run(main())
    assert orange(sent[-1]) and not done


# ── Turn end, connect, cues ──────────────────────────────────────────────────

def test_leds_off_goes_back_to_orange_even_inside_the_turns_lock():
    """cleanup_esphome clears the ring with voice_lock still held."""
    async def main():
        leds_off, _ = _controller_leds()
        dot = Dot()
        await leds_off(dot)
        _lock(dot)
        await offline()
        await leds_off(dot)
        await normal()
        await leds_off(dot)
        return dot.sent
    sent = asyncio.run(main())
    assert sent[0] == OFF and orange(sent[1]) and sent[2] == OFF and len(sent) == 3


def test_the_countdown_wins_over_orange_at_a_turn_end():
    async def main():
        leds_off, _ = _controller_leds()
        dot = Dot()
        await offline()
        em_timerring.start(dot.device_id, 600, 600)
        await leds_off(dot)
        return dot.sent[-1]
    assert asyncio.run(main())["pattern"] == "countdown"


@pytest.mark.parametrize("phase", ["listening", "thinking", "speaking"])
def test_an_alarm_ending_inside_a_turn_does_not_paint_orange(phase):
    async def main():
        leds_off, _ = _controller_leds()
        dot = Dot()
        setattr(dot, phase, True)
        await offline()
        await leds_off(dot)
        return dot.sent
    assert asyncio.run(main()) == [OFF]


def test_a_turn_end_cue_plays_out_then_orange_returns():
    async def main():
        _, turn_end = _controller_leds()
        dot = Dot()
        await offline()
        dot.led_scene = {"error_anim": {"pattern": "pulse", "ttlSec": 0.2}}
        dot.last_turn_outcome = "timeout"
        await turn_end(dot)
        await asyncio.sleep(0.1)
        during = dot.sent[-1]
        await asyncio.sleep(0.2)
        return during, dot.sent[-1]
    during, after = asyncio.run(main())
    assert during["pattern"] == "pulse" and orange(after)


def test_a_dot_that_connects_during_the_outage_is_painted():
    """handle_control registers it, then calls leds_off."""
    async def main():
        leds_off, _ = _controller_leds()
        await offline()
        dot = Dot("NEW")
        await leds_off(dot)
        return dot.sent
    sent = asyncio.run(main())
    assert len(sent) == 1 and orange(sent[0])
    connect = _sources.code_only(_sources.def_source("handle_control"))
    assert connect.index("em_state.devices[device_id] = device") < connect.index("await leds_off(device)")


def test_every_spec_sent_is_noted():
    code = _sources.code_only(_sources.def_source("send_led_anim"))
    assert code.index("em_offlinering.note(self, anim)") < code.index("send_control(")


# ── Timer end ────────────────────────────────────────────────────────────────

async def _hub_cancel(dot):
    req = Request({"device_id": dot.device_id, "action": "cancel"})
    assert (await em_routes_internal._post_internal_led_countdown(req)).status == 200


@pytest.mark.parametrize("cancel", [_hub_cancel, em_timerring.clear_ha])
def test_timer_cancel_goes_back_to_orange_only_when_idle(cancel):
    async def main():
        dot = Dot()
        out = []
        for outage, turn in ((True, False), (False, False), (True, True)):
            await (offline() if outage else normal())
            em_timerring.start(dot.device_id, 600, 600)
            undo = _lock(dot) if turn else lambda: None
            await cancel(dot)
            out.append(dot.sent[-1])
            undo()
        return out
    idle, up, in_turn = asyncio.run(main())
    assert orange(idle)
    assert up == OFF
    assert in_turn == OFF


def test_hub_cancel_leaves_a_ringing_alarm_alone():
    async def main():
        dot = Dot()
        undo = BUSY["alarm"](dot)
        await offline()
        await _hub_cancel(dot)
        sent = list(dot.sent)
        undo()
        return sent
    assert asyncio.run(main()) == []


# ── A wake crossing one of our sends ─────────────────────────────────────────

LISTENING = em_scenes.resolve({})["listening_anim"]


def _wake(**kw):
    return {"type": "oww_wake", "score": 0.9, "threshold": 0.5, "ageMs": 40,
            "session": 7, **kw}


@pytest.mark.parametrize("last", ["orange", "normal", "expiry", "timer_cancel"])
def test_a_wake_that_crossed_our_send_gets_its_listening_ring_back(last):
    async def main():
        dot = Dot()
        await offline()
        if last == "normal":
            await normal()
        elif last == "expiry":
            em_offlinering._deadline = em_offlinering._now() - 1
            await asyncio.sleep(0.1)
        elif last == "timer_cancel":
            em_offlinering._deadline = None
            await _hub_cancel(dot)
        assert orange(dot.sent[-1]) if last == "orange" else dot.sent[-1] == OFF
        undo = _listen_wake(dot)
        await em_offlinering.wake_arrived(dot, _wake())
        undo()                      # the listener took it; arbitration is next
        n = len(dot.sent)
        await offline()             # none of these may touch it now
        await normal()
        await asyncio.sleep(0.1)
        return dot.sent[n - 1], dot.sent[n:]
    assert asyncio.run(main()) == (LISTENING, [])


def test_orange_painted_long_ago_is_still_replaced_by_listening():
    async def main():
        dot = Dot()
        await offline()
        _age(dot, 60)
        await em_offlinering.wake_arrived(dot, _wake())
        return dot.sent[-1]
    assert asyncio.run(main()) == LISTENING


def _age(dot, seconds):
    """Move everything recorded about the Dot's ring into the past."""
    anim, sent = dot.ring_spec
    dot.ring_spec = (anim, sent - seconds)
    dot.offline_ring_sent -= seconds


NO_REPAINT = {
    "muted": (_set(muted=True), {}),
    "over_playback": (lambda d: None, {"barge": True}),
    "barge": (_set(barge_detected=True), {}),
    "in_a_turn": (_lock, {}),
    "speaking": (_set(speaking=True), {}),
    "no_led_anim": (_set(led_anim_capable=False), {}),
    "wake_word_off": (lambda d: setattr(d, "wake_word_enabled", False), {}),
    "extra_wake_word": (lambda d: None, {"model": "hey_princess_mermaid"}),
    "too_old": (lambda d: None, {"ageMs": 4500}),
    "closed_session": (lambda d: d.listen_router._remember_closed(7), {}),
    "another_ring_since": (_foreign(em_timers.TIMER_ANIM), {}),
    "no_listening_anim": (lambda d: setattr(d, "led_scene", {}), {}),
}


@pytest.mark.parametrize("why", NO_REPAINT)
def test_wakes_that_get_no_repaint(why):
    apply, extra = NO_REPAINT[why]

    async def main():
        dot = Dot()
        await offline()
        await normal()
        n = len(dot.sent)
        apply(dot)
        await em_offlinering.wake_arrived(dot, _wake(**extra))
        return dot.sent[n:]
    assert asyncio.run(main()) == []


def test_without_a_recent_offline_send_a_wake_sends_nothing():
    """An ordinary wake, and an off from an ordinary turn end, add no message."""
    async def main():
        leds_off, _ = _controller_leds()
        fresh, ended, old = Dot("A"), Dot("B"), Dot("C")
        await leds_off(ended)
        await em_offlinering._send_one(old, OFF)
        old.offline_ring_sent = em_offlinering._now() - em_offlinering.WAKE_RACE_S - 1
        for dot in (fresh, ended, old):
            await em_offlinering.wake_arrived(dot, _wake())
        return fresh.sent, ended.sent, old.sent
    assert asyncio.run(main()) == ([], [OFF], [OFF])


def test_a_malformed_age_does_not_lose_the_repaint():
    async def main():
        dot = Dot()
        await offline()
        await em_offlinering.wake_arrived(dot, _wake(ageMs="x"))
        return dot.sent[-1]
    assert asyncio.run(main()) == LISTENING


@pytest.mark.parametrize("private", [True, False])
def test_the_controller_repaints_before_the_listener_acts(private):
    """The real _on_oww_wake: queued, then repainted, before arbitration."""
    ns = {"em_offlinering": em_offlinering, "em_listen": em_listen,
          "em_shadow": em_shadow, "em_multiwake": em_offlinering.em_multiwake,
          "asyncio": asyncio, "Device": object,
          "em_wakeverify": SimpleNamespace(classify=lambda *_: "stream"),
          "_consider_on_device_wake_sample": lambda *_: None,
          "_wake_dating": lambda _d, ev: (ev["arrived"], "test"),
          "log": SimpleNamespace(info=lambda *_: None, warning=lambda *_: None,
                                 debug=lambda *_: None)}
    exec(_sources.def_source("_on_oww_wake"), ns)

    async def main():
        dot = Dot()
        dot.listen_view = SimpleNamespace(streams=not private)
        dot.oww_on_device = em_shadow.MODE_ON
        dot.shadow = em_shadow.ShadowTracker()
        await offline()
        await ns["_on_oww_wake"](dot, _wake() if private else _wake(session=None))
        waiting = not dot.listen_wakes.empty() if private else dot.pending_wake.peek()
        return waiting, dot.sent[-1]
    assert asyncio.run(main()) == (True, LISTENING)


def test_a_wake_nobody_will_take_does_not_hold_the_ring():
    async def main():
        stale, left_over = Dot("A"), Dot("B")
        stale.pending_wake.offer(0.9, 0.5, 0, at_now=em_shadow.now() - 5)
        _listen_wake(left_over)
        left_over.private_listening = False
        return await offline()
    assert asyncio.run(main())["painted"] == 2


# ── A stalled socket ─────────────────────────────────────────────────────────

def _stall(dot):
    async def never(anim):
        em_offlinering.note(dot, anim)
        await asyncio.sleep(3600)
    dot.send_led_anim = never


def test_the_send_timeout_fits_inside_the_hubs():
    # set_normal and the sweep can each wait one timeout; the hub waits 3s.
    assert 0 < em_offlinering.SEND_TIMEOUT_S <= 1.0


def test_stalled_dots_delay_nobody(monkeypatch, caplog):
    monkeypatch.setattr(em_offlinering, "SEND_TIMEOUT_S", 0.2)

    async def main():
        bad = [Dot(f"BAD{i}") for i in range(4)]
        good = Dot("GOOD")
        for dot in bad:
            _stall(dot)
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        request = asyncio.ensure_future(offline())
        await asyncio.sleep(0.05)
        early = list(good.sent)
        up = await request
        down = await normal()
        return early, up, down, good.sent, loop.time() - t0
    early, up, down, sent, took = asyncio.run(main())
    assert len(early) == 1 and orange(early[0]), "sent while the others stall"
    assert (up["painted"], down["cleared"]) == (1, 1)
    assert sent[-1] == OFF
    assert took < 0.7, "one timeout per call, not one per Dot"
    assert "BAD0" in caplog.text and "TimeoutError" in caplog.text


def test_a_stalled_dot_does_not_hold_the_sweep(monkeypatch):
    monkeypatch.setattr(em_offlinering, "SEND_TIMEOUT_S", 0.05)

    async def main():
        bad, late = Dot("BAD"), Dot("LATE")
        _stall(bad)
        late.listening = True
        await offline()
        late.listening = False
        await asyncio.sleep(0.2)
        return late.sent
    assert orange(asyncio.run(main())[-1])


def test_a_stalled_repaint_does_not_hold_the_wake(monkeypatch):
    monkeypatch.setattr(em_offlinering, "SEND_TIMEOUT_S", 0.05)

    async def main():
        dot = Dot()
        await offline()
        _stall(dot)
        await asyncio.wait_for(em_offlinering.wake_arrived(dot, _wake()), 1)
    asyncio.run(main())


# ── A mute longer than the Dot's own TTL ─────────────────────────────────────

@pytest.mark.parametrize("into_ttl, repainted", [(60, False), (182, True), (400, True)])
def test_unmute_repaints_orange_once_the_dots_own_ring_has_run_out(into_ttl, repainted):
    async def main():
        dot = Dot()
        await offline(180)
        dot.muted = True
        _age(dot, into_ttl)
        await offline(180)          # refreshes go on; a muted Dot is skipped
        await asyncio.sleep(0.1)
        muted = len(dot.sent)
        dot.muted = False
        await asyncio.sleep(0.1)    # sweeps only, no hub refresh
        return muted, dot.sent
    muted, sent = asyncio.run(main())
    assert muted == 1
    assert len(sent) == (2 if repainted else 1) and orange(sent[-1])
