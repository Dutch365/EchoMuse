"""
HV-176: POST /api/internal/oww_extra_install and GET
/api/internal/oww_models_state — a personal wake model (owwExtraModels)
replaced in place on the Dots, the way oww_install does Hey Leo, without
touching any config key.

The secret is a test value. Requests are built with the helpers of
test_internal_oww_install so both routes are driven through the same
multipart reader and gates as production.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging

from unittest.mock import Mock

import pytest
from aiohttp import MultipartWriter
from aiohttp.http import HttpVersion
from aiohttp.http_parser import RawRequestMessage
from aiohttp.streams import StreamReader
from aiohttp.web_request import Request
from multidict import CIMultiDict
from yarl import URL

import em_db
import em_internal_install as gate
import em_multiwake
import em_routes_internal as R
import em_state
import _sources

from test_internal_oww_install import (
    INSIDE,
    SECRET,
    _closed_request,
    _headers,
    _outside,
    _request,
)

GROK = "hey_grok"
MERMAID = "hey_princess_mermaid"
LEO = "hey_leo_v6"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "em.db"))
    monkeypatch.setenv(gate.SECRET_ENV, SECRET)
    em_db.init(str(tmp_path / "em.db"))
    monkeypatch.setattr(em_multiwake, "_catalogue", em_multiwake.parse_catalogue([
        {"id": "grok", "phrase": "hey grok", "model": GROK, "person": "shawn"},
        {"id": "mermaid", "phrase": "hey princess mermaid", "model": MERMAID},
        {"id": "off", "phrase": "hey off", "model": "hey_off", "enabled": False},
        {"id": "leo", "phrase": "hey leo", "model": LEO},
    ]))
    monkeypatch.setattr(R.em_oww_check, "problem", lambda data: None)
    em_state.devices.clear()
    yield tmp_path
    em_state.devices.clear()


def _extra(model, threshold=0.7):
    return {"model": model, "threshold": threshold, "personal": True}


def _device(device_id, label, extras, primary=LEO):
    em_db._conn.execute(
        "INSERT INTO devices (device_id, label, approved) VALUES (?, ?, 1)",
        (device_id, label),
    )
    em_db._conn.commit()
    em_db.set_device_config_sections(device_id, ["wakeword"])
    em_db.set_device_config(device_id, {
        "owwModel": primary, "owwThreshold": 0.5, "owwExtraModels": extras,
    })


def _fleet(tmp_path):
    grok_path = str(tmp_path / "oww_models" / f"{GROK}.onnx")
    _device("DOT-A", "kitchen", [_extra(grok_path, 0.72), _extra(MERMAID, 0.65)])
    _device("DOT-B", "office", [_extra(MERMAID, 0.6)])
    _device("DOT-C", "porch", [_extra(grok_path, 0.8)])
    return grok_path


def _configs():
    return {d: (em_db.get_device_config(d), em_db.get_device_config_sections(d),
                em_db.get_effective_device_config(d))
            for d in ("DOT-A", "DOT-B", "DOT-C")
            if em_db.get_device(d) is not None}


class _Sink:
    def __init__(self):
        self.buf = bytearray()

    async def write(self, data):
        self.buf.extend(data)


async def _form(model=None, filename=f"{GROK}.onnx", devices=None, **texts):
    writer = MultipartWriter("form-data")
    if model is not None:
        part = writer.append(model)
        part.set_content_disposition("form-data", name="model", filename=filename)
    if devices is not None:
        listed = writer.append(json.dumps(devices))
        listed.set_content_disposition("form-data", name="devices")
    for name, value in texts.items():
        part = writer.append(str(value))
        part.set_content_disposition("form-data", name=name)
    sink = _Sink()
    await writer.write(sink)
    return bytes(sink.buf), writer.headers["Content-Type"]


def _post(model=None, **kw):
    async def run():
        body, ctype = await _form(model, **kw)
        request = _request(body, _headers(extra={"Content-Type": ctype}), INSIDE)
        response = await R._post_internal_oww_extra_install(request)
        return response.status, json.loads(response.text)
    return asyncio.run(run())


def _bare(method: str, path: str, headers: dict, remote: str) -> Request:
    """A bodiless request at `path`."""
    loop = asyncio.get_running_loop()
    protocol = Mock()
    payload = StreamReader(protocol, 2 ** 16, loop=loop)
    payload.feed_eof()
    msg = RawRequestMessage(
        method, path, HttpVersion(1, 1), CIMultiDict(headers),
        (), False, False, False, False, URL(path),
    )
    return Request(msg, payload, protocol, Mock(), Mock(), loop, remote=remote)


class _Live:
    def __init__(self):
        self.sent = []


def _fake_devices(monkeypatch, *, installed_md5=None, sync_ok=True):
    """Every Dot 'holds' what the controller has, unless told otherwise."""
    calls = []

    async def sync(live, device_id):
        calls.append(("sync", device_id))
        return {"ok": sync_ok(device_id) if callable(sync_ok) else sync_ok, "pushed": []}

    async def device_state(live):
        device_id = live.device_id
        calls.append(("state", device_id))
        path = R.em_oww_models.models_dir() / f"{GROK}.onnx"
        md5 = hashlib.md5(path.read_bytes()).hexdigest() if path.is_file() else None
        if installed_md5 is not None:
            md5 = installed_md5(device_id, md5)
        return {"installed": {f"{GROK}.onnx": (md5, 1)} if md5 else {}, "free_mb": 300}

    async def push_config(device_id, live, catch_up=True):
        calls.append(("push", device_id))

    monkeypatch.setattr(R.em_oww_sync, "sync", sync)
    monkeypatch.setattr(R.em_oww_sync, "device_state", device_state)
    monkeypatch.setattr(R.em_oww_sync, "push_config", push_config)
    return calls


def _online(*ids):
    for device_id in ids:
        live = _Live()
        live.device_id = device_id
        em_state.devices[device_id] = live


# ── Gates ────────────────────────────────────────────────────────────────────

def test_both_routes_refuse_before_reading_the_body(monkeypatch):
    for name in ("_post_internal_oww_extra_install", "_get_internal_oww_models_state"):
        body = _sources.def_source(name)
        assert "_refuse_before_body" in body
        assert "require_admin" not in body
    post = _sources.def_source("_post_internal_oww_extra_install")
    assert post.index("_refuse_before_body") < post.index("_form(")

    async def run():
        wrong = await R._post_internal_oww_extra_install(
            _closed_request(_headers("nope"), INSIDE))
        missing = await R._post_internal_oww_extra_install(
            _closed_request(_headers(None), INSIDE))
        outside = await R._post_internal_oww_extra_install(
            _closed_request(_headers(), _outside()))
        state_wrong = await R._get_internal_oww_models_state(
            _closed_request(_headers("nope"), INSIDE))
        state_outside = await R._get_internal_oww_models_state(
            _closed_request(_headers(), _outside()))
        monkeypatch.delenv(gate.SECRET_ENV)
        disabled = await R._post_internal_oww_extra_install(
            _closed_request(_headers(), INSIDE))
        return [r.status for r in (wrong, missing, outside, state_wrong,
                                   state_outside, disabled)], [r.text for r in (wrong, missing)]

    statuses, texts = asyncio.run(run())
    assert statuses == [403, 403, 403, 403, 403, 404]
    assert all(SECRET not in t for t in texts)


def test_ingress_middleware_lets_the_new_routes_through(monkeypatch):
    from aiohttp import web

    import em_api
    import em_http
    import em_ingressauth

    monkeypatch.setattr(em_ingressauth, "INGRESS_ONLY", True)

    async def handler(request):
        return em_http.ok({})

    async def one(method, path, remote=INSIDE):
        request = _bare(method, path, {}, remote)
        try:
            return (await em_api._ingress_only_middleware(request, handler)).status
        except web.HTTPException as exc:
            return exc.status

    async def run():
        return (
            await one("POST", "/api/internal/oww_extra_install"),
            await one("GET", "/api/internal/oww_models_state"),
            await one("GET", "/api/internal/oww_extra_install"),
            await one("POST", "/api/internal/oww_models_state"),
            await one("GET", "/api/internal/oww_models_state", _outside()),
        )

    assert asyncio.run(run()) == (200, 200, 403, 403, 403)


# ── Which models may be replaced ─────────────────────────────────────────────

def test_refuses_a_non_personal_a_disabled_and_a_primary_stem(tmp_path, monkeypatch):
    _fleet(tmp_path)
    calls = _fake_devices(monkeypatch)
    _online("DOT-A", "DOT-B", "DOT-C")
    for name in ("hey_jarvis_v0.1.onnx", "hey_off.onnx", f"{LEO}.onnx"):
        status, body = _post(b"onnx", filename=name)
        assert (status, body["code"]) == (400, "not_personal"), name
    assert calls == []
    assert not (R.em_oww_models.models_dir() / f"{LEO}.onnx").exists()


def test_a_catalogue_stem_that_is_some_dots_primary_is_refused(tmp_path, monkeypatch):
    _fleet(tmp_path)
    _device("DOT-D", "den", [], primary=f"/data/oww_models/{GROK}.onnx")
    status, body = _post(b"onnx")
    assert (status, body["code"]) == (400, "not_personal")


def test_invalid_model_and_unknown_device(tmp_path, monkeypatch):
    _fleet(tmp_path)
    _fake_devices(monkeypatch)
    monkeypatch.setattr(R.em_oww_check, "problem", lambda data: "no input")
    status, body = _post(b"onnx")
    assert (status, body["code"]) == (400, "invalid_model")
    monkeypatch.setattr(R.em_oww_check, "problem", lambda data: None)
    status, body = _post(b"onnx", devices=["DOT-A", "NO-SUCH"])
    assert (status, body["code"]) == (400, "unknown_device")
    assert not (R.em_oww_models.models_dir() / f"{GROK}.onnx").exists()
    status, body = _post(b"", filename=f"{GROK}.onnx")
    assert (status, body["code"]) == (400, "empty_upload")
    status, body = _post(b"x", filename="../hey_grok.sh")
    assert (status, body["code"]) == (400, "invalid_filename")


# ── Install ──────────────────────────────────────────────────────────────────

def test_stores_under_the_stem_keeps_prev_and_targets_only_listing_dots(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    _fleet(tmp_path)
    calls = _fake_devices(monkeypatch)
    _online("DOT-A", "DOT-B")  # DOT-C is offline
    directory = R.em_oww_models.models_dir()
    before = _configs()

    status, first = _post(b"model-one")
    assert status == 200, first
    assert not (directory / f"{GROK}.onnx.prev").exists()

    status, body = _post(b"model-two")
    assert status == 200, body
    assert (directory / f"{GROK}.onnx").read_bytes() == b"model-two"
    assert (directory / f"{GROK}.onnx.prev").read_bytes() == b"model-one"
    assert [p.name for p in directory.glob("*.tmp")] == []

    status, body = _post(b"model-three")
    assert (directory / f"{GROK}.onnx.prev").read_bytes() == b"model-two"

    assert body["model"] == {
        "file": f"{GROK}.onnx",
        "md5": hashlib.md5(b"model-three").hexdigest(),
        "size": len(b"model-three"),
    }
    assert body["targets"] == 2 and body["pushed"] == 1
    rows = {r["id"]: r for r in body["devices"]}
    assert set(rows) == {"DOT-A", "DOT-C"}  # DOT-B does not list hey_grok
    assert rows["DOT-A"] == {"id": "DOT-A", "label": "kitchen", "ok": True, "md5_ok": True}
    assert rows["DOT-C"]["ok"] is False
    assert rows["DOT-C"]["stage_failed"] == "offline"
    assert ("sync", "DOT-B") not in calls and ("sync", "DOT-C") not in calls
    assert calls[-3:] == [("sync", "DOT-A"), ("state", "DOT-A"), ("push", "DOT-A")]

    assert _configs() == before  # nothing about any Dot's config changed
    assert SECRET not in caplog.text


def test_named_devices_and_one_that_does_not_list_the_stem(tmp_path, monkeypatch):
    _fleet(tmp_path)
    calls = _fake_devices(monkeypatch)
    _online("DOT-A", "DOT-B", "DOT-C")
    status, body = _post(b"m", devices=["DOT-C", "DOT-B"])
    assert status == 200
    assert [(r["id"], r["ok"], r.get("stage_failed")) for r in body["devices"]] == [
        ("DOT-C", True, None), ("DOT-B", False, "not_configured")]
    assert ("sync", "DOT-B") not in calls and ("sync", "DOT-A") not in calls


def test_md5_mismatch_is_a_failure_and_nothing_is_pushed(tmp_path, monkeypatch):
    _fleet(tmp_path)
    calls = _fake_devices(
        monkeypatch,
        installed_md5=lambda device_id, md5: "0" * 32 if device_id == "DOT-A" else md5)
    _online("DOT-A", "DOT-C")
    before = _configs()
    status, body = _post(b"m")
    rows = {r["id"]: r for r in body["devices"]}
    assert rows["DOT-A"] == {"id": "DOT-A", "label": "kitchen", "ok": False,
                             "md5_ok": False, "stage_failed": "md5"}
    assert rows["DOT-C"]["ok"] is True and rows["DOT-C"]["md5_ok"] is True
    assert ("push", "DOT-A") not in calls and ("push", "DOT-C") in calls
    assert body["pushed"] == 1 and body["targets"] == 2
    assert _configs() == before


def test_a_failed_sync_is_an_assets_failure(tmp_path, monkeypatch):
    _fleet(tmp_path)
    calls = _fake_devices(monkeypatch, sync_ok=lambda d: d != "DOT-A")
    _online("DOT-A", "DOT-C")
    status, body = _post(b"m")
    rows = {r["id"]: r for r in body["devices"]}
    assert rows["DOT-A"]["stage_failed"] == "assets"
    assert ("state", "DOT-A") not in calls and ("push", "DOT-A") not in calls
    assert rows["DOT-C"]["ok"] is True


def test_a_push_error_is_reported(tmp_path, monkeypatch):
    _fleet(tmp_path)
    _fake_devices(monkeypatch)

    async def push_config(device_id, live, catch_up=True):
        raise ConnectionError("gone")

    monkeypatch.setattr(R.em_oww_sync, "push_config", push_config)
    _online("DOT-A")
    status, body = _post(b"m", devices=["DOT-A"])
    assert body["devices"] == [{"id": "DOT-A", "label": "kitchen", "ok": False,
                                "md5_ok": True, "stage_failed": "push"}]


def test_the_config_push_is_the_real_one_and_keeps_the_config(tmp_path, monkeypatch):
    """push_config re-sends the effective config untouched (no key added)."""
    _fleet(tmp_path)
    _fake_devices(monkeypatch)
    sent = []

    class Live:
        device_id = "DOT-A"
        oww_shadow_capable = True
        mic_capable = True
        capabilities = ["oww_extras"]

        async def send_control(self, msg):
            sent.append(msg)

    monkeypatch.setattr(R.em_oww_sync, "push_config", PUSH_CONFIG)
    monkeypatch.setattr(em_multiwake, "_ready", {"DOT-A": {GROK, MERMAID}})
    monkeypatch.setattr(em_multiwake, "_pushed", {})
    em_state.devices["DOT-A"] = Live()
    status, body = _post(b"m", devices=["DOT-A"])
    assert body["devices"][0]["ok"] is True
    assert len(sent) == 1 and sent[0]["type"] == "config"
    assert sent[0]["owwModel"] == LEO
    assert [x["threshold"] for x in sent[0]["owwExtraModels"]] == [0.72, 0.65]


PUSH_CONFIG = R.em_oww_sync.push_config


# ── Rollback ─────────────────────────────────────────────────────────────────

def test_restore_prev(tmp_path, monkeypatch):
    _fleet(tmp_path)
    calls = _fake_devices(monkeypatch)
    _online("DOT-A")
    directory = R.em_oww_models.models_dir()

    status, body = _post(None, stem=GROK, restore_prev="1")
    assert (status, body["code"]) == (404, "no_prev")

    _post(b"good")
    _post(b"bad")
    calls.clear()
    before = _configs()
    status, body = _post(None, stem=GROK, restore_prev="1")
    assert status == 200, body
    assert body["restored"] is True
    assert (directory / f"{GROK}.onnx").read_bytes() == b"good"
    assert (directory / f"{GROK}.onnx.prev").read_bytes() == b"good"
    assert body["model"]["md5"] == hashlib.md5(b"good").hexdigest()
    rows = {r["id"]: r for r in body["devices"]}
    assert rows["DOT-A"]["ok"] is True and rows["DOT-A"]["md5_ok"] is True
    assert ("push", "DOT-A") in calls
    assert _configs() == before

    status, body = _post(None, stem="hey_jarvis_v0.1", restore_prev="1")
    assert (status, body["code"]) == (400, "not_personal")


# ── oww_models_state ─────────────────────────────────────────────────────────

def _state(monkeypatch, listings, timeout=0.2):
    monkeypatch.setattr(R, "_STATE_TIMEOUT_S", timeout)
    calls = []

    async def device_state(live):
        calls.append(live.device_id)
        got = listings[live.device_id]
        if got == "hang":
            await asyncio.sleep(30)
        if got == "error":
            raise RuntimeError("shell down")
        return {"installed": got, "free_mb": 300}

    async def sync(*a, **k):
        raise AssertionError("the state route must never sync")

    monkeypatch.setattr(R.em_oww_sync, "device_state", device_state)
    monkeypatch.setattr(R.em_oww_sync, "sync", sync)

    async def run():
        request = _bare("GET", "/api/internal/oww_models_state", _headers(), INSIDE)
        response = await R._get_internal_oww_models_state(request)
        return response.status, json.loads(response.text)

    return asyncio.run(run()), calls


def test_models_state_shape_offline_and_timeout(tmp_path, monkeypatch):
    _fleet(tmp_path)
    directory = R.em_oww_models.models_dir()
    directory.mkdir(parents=True)
    (directory / f"{GROK}.onnx").write_bytes(b"grok")
    grok = hashlib.md5(b"grok").hexdigest()
    _online("DOT-A", "DOT-B")
    em_state.devices["DOT-A"].device_id = "DOT-A"
    listings = {
        "DOT-A": {f"{GROK}.onnx": (grok, 1), f"{LEO}.onnx": ("a" * 32, 1),
                  f"{MERMAID}.onnx": ("b" * 32, 1)},
        "DOT-B": "hang",
    }
    (status, body), calls = _state(monkeypatch, listings)
    assert status == 200
    assert body["controller"][f"{GROK}.onnx"] == grok
    assert f"{LEO}.onnx" in body["controller"]  # null when this image lacks it
    devices = {d["id"]: d for d in body["devices"]}
    assert set(devices) == {"DOT-A", "DOT-B", "DOT-C"}
    assert devices["DOT-A"] == {
        "id": "DOT-A", "label": "kitchen", "connected": True,
        "primary": {"file": f"{LEO}.onnx", "md5": "a" * 32},
        "extras": [{"stem": GROK, "md5": grok, "threshold": 0.72},
                   {"stem": MERMAID, "md5": "b" * 32, "threshold": 0.65}],
    }
    # Timed out: connected, but nothing is claimed about what it holds.
    assert devices["DOT-B"]["connected"] is True
    assert devices["DOT-B"]["primary"] == {"file": f"{LEO}.onnx", "md5": None}
    assert devices["DOT-B"]["extras"] == [{"stem": MERMAID, "md5": None, "threshold": 0.6}]
    assert devices["DOT-C"]["connected"] is False
    assert devices["DOT-C"]["extras"][0]["md5"] is None
    assert sorted(calls) == ["DOT-A", "DOT-B"]


def test_models_state_is_concurrent_and_bounded(tmp_path, monkeypatch):
    _fleet(tmp_path)
    _online("DOT-A", "DOT-B", "DOT-C")
    import time
    started = time.monotonic()
    (status, body), _calls = _state(
        monkeypatch, {"DOT-A": "hang", "DOT-B": "hang", "DOT-C": "error"}, timeout=0.3)
    elapsed = time.monotonic() - started
    assert status == 200
    assert elapsed < 2.0  # two hung Dots cost one timeout, not two
    assert all(d["primary"]["md5"] is None for d in body["devices"])
