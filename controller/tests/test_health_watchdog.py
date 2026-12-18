"""
#953: a hung controller is restarted.

A wedged event loop leaves the container running and every Echo silent, and
nothing noticed. `GET /api/health` answers on the loop with no I/O; the HA
add-on's Supervisor `watchdog:` and the image's Docker HEALTHCHECK probe it,
neither through the ingress gateway.
"""

import asyncio
import re
from pathlib import Path
from unittest.mock import Mock

import yaml
from aiohttp import web
from aiohttp.http import HttpVersion
from aiohttp.http_parser import RawRequestMessage
from aiohttp.streams import StreamReader
from aiohttp.web_request import Request
from multidict import CIMultiDict
from yarl import URL

import _sources
import em_ingressauth

CONTROLLER = Path(__file__).resolve().parents[1]
OUTSIDE = "192.168.1.50"   # a LAN peer, not the ingress gateway


def _request(method: str, path: str, remote: str) -> Request:
    loop = asyncio.get_running_loop()
    protocol = Mock()
    payload = StreamReader(protocol, 2 ** 16, loop=loop)
    payload.feed_eof()
    msg = RawRequestMessage(
        method, path, HttpVersion(1, 1), CIMultiDict(),
        (), False, False, False, False, URL(path),
    )
    return Request(msg, payload, protocol, Mock(), Mock(), loop, remote=remote)


def test_health_answers_ok_with_no_session():
    import em_routes_system

    async def run():
        resp = await em_routes_system._get_health(
            _request("GET", "/api/health", OUTSIDE))
        return resp.status, resp.content_type, resp.text
    assert asyncio.run(run()) == (200, "text/plain", "ok")


def test_health_is_registered_public_and_does_no_io():
    _, fn = _sources.find_def("_get_health")
    assert not fn.decorator_list, "liveness must not need a session"
    code = _sources.code_only(_sources.def_source("_get_health"))
    # Nothing awaited: a probe that waits on the DB or a device reports a busy
    # controller as dead, and a restart drops every Echo.
    assert "await" not in code
    assert "db." not in code and "run_in_executor" not in code
    src = _sources.source(CONTROLLER / "em_routes_system.py")
    assert 'add_get("/api/health",' in src


def test_health_through_the_full_app():
    """Answers over real HTTP from the module create_app registers."""
    from aiohttp.test_utils import TestClient, TestServer

    import em_routes_system

    async def run():
        app = web.Application()
        em_routes_system.register(app)
        async with TestClient(TestServer(app)) as client:
            r = await client.get("/api/health")
            return r.status, await r.text()
    assert asyncio.run(run()) == (200, "ok")


def test_ingress_only_lets_health_through_and_nothing_else(monkeypatch):
    import em_api
    import em_http

    monkeypatch.setattr(em_ingressauth, "INGRESS_ONLY", True)
    reached = []

    async def handler(request):
        reached.append((request.method, request.path))
        return em_http.ok({"reached": True})

    async def one(method, path, remote=OUTSIDE):
        try:
            response = await em_api._ingress_only_middleware(
                _request(method, path, remote), handler)
        except web.HTTPException as exc:
            return exc.status
        return response.status

    async def run():
        return {
            "get_health": await one("GET", "/api/health"),
            "post_health": await one("POST", "/api/health"),
            "devices": await one("GET", "/api/devices"),
            "status": await one("GET", "/api/system/status"),
            "near_miss": await one("GET", "/api/health/x"),
            "via_gateway": await one("GET", "/api/devices",
                                     em_ingressauth.INGRESS_GATEWAY_IP),
        }

    got = asyncio.run(run())
    assert got == {"get_health": 200, "post_health": 403, "devices": 403,
                   "status": 403, "near_miss": 403, "via_gateway": 200}
    assert reached == [("GET", "/api/health"), ("GET", "/api/devices")]


def test_addon_watchdog_probes_health_on_the_ingress_port():
    for path in (CONTROLLER / "config.yaml",
                 CONTROLLER.parent / "controller-ea" / "config.yaml"):
        cfg = yaml.safe_load(path.read_text())
        m = re.fullmatch(r"http://\[HOST\]:\[PORT:(\d+)\]/api/health",
                         cfg.get("watchdog", ""))
        assert m, f"{path}: watchdog is {cfg.get('watchdog')!r}"
        assert int(m.group(1)) == cfg["ingress_port"], path


def _healthcheck_line() -> str:
    lines = (CONTROLLER / "Dockerfile").read_text().splitlines()
    instr = [ln for ln in lines if not ln.lstrip().startswith("#")]
    text = "\n".join(instr).replace("\\\n", " ")
    hits = [ln for ln in text.splitlines() if ln.startswith("HEALTHCHECK")]
    assert len(hits) == 1, hits
    return hits[0]


def _seconds(line: str, flag: str) -> int:
    m = re.search(rf"--{flag}=(\d+)s\b", line)
    assert m, f"HEALTHCHECK has no --{flag}"
    return int(m.group(1))


def test_dockerfile_healthcheck_is_conservative_and_probes_health():
    line = _healthcheck_line()
    interval, timeout = _seconds(line, "interval"), _seconds(line, "timeout")
    start = _seconds(line, "start-period")
    retries = int(re.search(r"--retries=(\d+)", line).group(1))
    # A restart drops every Echo: a transient stall must not cause one.
    assert interval >= 30 and retries >= 3 and start >= 60
    assert interval * retries >= 90
    assert timeout < interval
    assert "healthcheck.py" in line
    # The probe script is in the image.
    df = (CONTROLLER / "Dockerfile").read_text()
    assert re.search(r"^COPY [^\n]*\bhealthcheck\.py\b[^\n]* \./$", df, re.M)


def test_probe_script_targets_health_where_the_controller_binds():
    import healthcheck

    assert healthcheck.url({}) == "http://127.0.0.1:8768/api/health"
    assert healthcheck.url({"SERVER_HOST": "0.0.0.0", "API_PORT": "9000"}) \
        == "http://127.0.0.1:9000/api/health"
    assert healthcheck.url({"SERVER_HOST": "192.168.1.9"}) \
        == "http://192.168.1.9:8768/api/health"
    assert healthcheck.url({"SERVER_HOST": "fd00::5"}) \
        == "http://[fd00::5]:8768/api/health"
    # Exits before Docker's own timeout kills it.
    assert healthcheck.TIMEOUT_S < _seconds(_healthcheck_line(), "timeout")


def test_probe_script_reports_a_live_and_a_dead_controller():
    from aiohttp.test_utils import TestServer

    import em_routes_system
    import healthcheck

    async def run():
        app = web.Application()
        em_routes_system.register(app)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        env = {"SERVER_HOST": "127.0.0.1", "API_PORT": str(server.port)}
        loop = asyncio.get_running_loop()
        live = await loop.run_in_executor(None, healthcheck.main, env)
        await server.close()
        dead = await loop.run_in_executor(None, healthcheck.main, env)
        return live, dead

    assert asyncio.run(run()) == (0, 1)
