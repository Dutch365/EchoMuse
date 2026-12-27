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
import em_offlinering
import em_routes_internal
import em_scenes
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
