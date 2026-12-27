"""
Internal wake-word install for another Home Assistant add-on.

POST /api/internal/oww_install, POST /api/internal/oww_extra_install,
GET /api/internal/oww_models_state, POST /api/internal/led_countdown and
POST /api/internal/led_ring accept internal_install_secret. It is not an admin session and it is not
ingress. The gates in `_refuse_before_body` run before the body is read.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile

from aiohttp import web

import em_db as db
import em_device_config
import em_http
import em_internal_install as gate
import em_multiwake
import em_offlinering
import em_oww_assets
import em_oww_check
import em_oww_models
import em_oww_sync
import em_state

log = logging.getLogger("echomuse.api")

_MAX_DEVICES = 32
_DEVICES_FIELD_MAX = 65536
_TEXT_FIELD_MAX = 256


def register(app: web.Application) -> None:
    app.router.add_post("/api/internal/oww_install", _post_internal_oww_install)
    app.router.add_post("/api/internal/oww_extra_install", _post_internal_oww_extra_install)
    app.router.add_get("/api/internal/oww_models_state", _get_internal_oww_models_state)
    app.router.add_post("/api/internal/led_countdown", _post_internal_led_countdown)
    app.router.add_post("/api/internal/led_ring", _post_internal_led_ring)


def _refuse_before_body(request: web.Request) -> web.Response | None:
    """403 or 404, or None when the body may be read."""
    peer = request.remote
    if not gate.peer_in_ha_net(peer):
        log.info("internal oww install refused: peer")
        return em_http.error("forbidden", "Forbidden", 403)
    if gate.via_ingress(peer, request.headers.get("X-Ingress-Path")):
        log.info("internal oww install refused: ingress")
        return em_http.error("forbidden", "Forbidden", 403)
    secret = gate.configured_secret()
    if not gate.secret_configured(secret):
        log.info("internal oww install disabled")
        return em_http.error("not_found", "Not found", 404)
    presented = request.headers.get(gate.SECRET_HEADER, "")
    if not gate.secret_matches(presented, secret):
        log.info("internal oww install refused: secret")
        return em_http.error("forbidden", "Forbidden", 403)
    return None


async def _read_capped(field, limit: int) -> bytes | None:
    """The part body, or None when it grows past `limit`."""
    chunks = []
    total = 0
    while True:
        block = await field.read_chunk(64 * 1024)
        if not block:
            return b"".join(chunks)
        total += len(block)
        if total > limit:
            return None
        chunks.append(block)


async def _form(request: web.Request, text_fields: tuple[str, ...] = ()):
    """
    (error response or None, filename, model bytes, devices JSON text,
    {name: text} for each of `text_fields` present). The one multipart
    reader: every part is size-capped before it is kept.
    """
    reader = await request.multipart()
    filename = None
    data = None
    devices_raw = None
    texts: dict[str, str] = {}
    while True:
        field = await reader.next()
        if field is None:
            break
        if field.name == "model" and data is None:
            filename = field.filename or ""
            data = await _read_capped(field, em_oww_models.MAX_MODEL_BYTES)
            if data is None:
                return (em_http.error("too_large", "Model exceeds 20 MB limit", 413),
                        None, None, None, {})
        elif field.name == "devices" and devices_raw is None:
            raw = await _read_capped(field, _DEVICES_FIELD_MAX)
            if raw is None:
                return (em_http.error("too_large", "Device list is too large", 413),
                        None, None, None, {})
            devices_raw = raw.decode("utf-8", errors="replace")
        elif field.name in text_fields and field.name not in texts:
            raw = await _read_capped(field, _TEXT_FIELD_MAX)
            if raw is None:
                return (em_http.error("too_large", f"{field.name} is too large", 413),
                        None, None, None, {})
            texts[field.name] = raw.decode("utf-8", errors="replace").strip()
        else:
            await field.release()
    return None, filename, data, devices_raw, texts


async def _multipart(request: web.Request):
    """(error response or None, filename, model bytes, devices JSON text)."""
    err, filename, data, devices_raw, _texts = await _form(request)
    return err, filename, data, devices_raw


def _device_ids(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(value, list) or not value or len(value) > _MAX_DEVICES:
        return None
    if len(set(value)) != len(value):
        return None
    if not all(isinstance(item, str) and item and len(item) <= 64 for item in value):
        return None
    return value


def _snapshot(device_id: str) -> tuple[list, dict]:
    return (
        db.get_device_config_sections(device_id),
        db.get_device_config(device_id),
    )


def _restore(device_id: str, snap: tuple[list, dict]) -> None:
    sections, config = snap
    db.set_device_config_sections(device_id, sections)
    db.set_device_config(device_id, config)


def _point_model(device_id: str, model_path: str) -> None:
    """Store owwModel on this Dot. The asset planner reads that stored value."""
    sections = db.get_device_config_sections(device_id)
    if "wakeword" not in sections:
        db.set_device_config_sections(device_id, [*sections, "wakeword"])
    current = db.get_device_config(device_id)
    db.set_device_config(device_id, {**current, "owwModel": model_path})


def _store_model(fname: str, data: bytes) -> str:
    directory = em_oww_models.models_dir()
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        dest = directory / fname
        os.replace(tmp_path, dest)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return str(dest.resolve())


async def _install_one(device_id: str, model_path: str) -> dict:
    """
    Install assets for the stored model, then keep the new owwModel only
    when the read-back matches. A failed install restores the previous config.

    The config write happens before the asset sync because the planner
    reads the stored owwModel. The write is rolled back when the sync or
    the read-back fails, so the Dot stays on its previous model.
    """
    failed = {"id": device_id, "ok": False, "readback_ok": False}
    live = em_state.devices.get(device_id)
    if live is None:
        failed["stage_failed"] = "assets"
        return failed

    loop = asyncio.get_running_loop()
    snap = await loop.run_in_executor(None, _snapshot, device_id)
    try:
        await loop.run_in_executor(None, _point_model, device_id, model_path)
        result = await em_oww_sync.sync(live, device_id)
    except Exception as exc:
        log.info("internal oww install %s assets error: %s", device_id, type(exc).__name__)
        await loop.run_in_executor(None, _restore, device_id, snap)
        failed["stage_failed"] = "assets"
        return failed

    if not result.get("ok"):
        log.info("internal oww install %s assets failed", device_id)
        await loop.run_in_executor(None, _restore, device_id, snap)
        failed["stage_failed"] = "assets"
        return failed

    effective = await loop.run_in_executor(None, db.get_effective_device_config, device_id)
    readback_ok = (effective.get("owwModel") or "") == model_path
    if not readback_ok:
        log.info("internal oww install %s read-back mismatch", device_id)
        await loop.run_in_executor(None, _restore, device_id, snap)
        failed["stage_failed"] = "readback"
        failed["readback_ok"] = False
        return failed

    try:
        await em_device_config.apply_live_config(device_id, live, effective)
    except Exception as exc:
        log.info("internal oww install %s push error: %s", device_id, type(exc).__name__)
        await loop.run_in_executor(None, _restore, device_id, snap)
        failed["stage_failed"] = "push"
        return failed

    log.info("internal oww install %s ok", device_id)
    return {"id": device_id, "ok": True, "readback_ok": True}


async def _post_internal_oww_install(request: web.Request) -> web.Response:
    """
    POST /api/internal/oww_install

    Multipart fields: `model` (.onnx) and `devices` (JSON list of device
    ids). Header X-EM-Install-Secret. Per device the body is
    {id, ok, stage_failed?, readback_ok}.
    """
    refused = _refuse_before_body(request)
    if refused is not None:
        return refused

    err, filename, data, devices_raw = await _multipart(request)
    if err is not None:
        return err
    fname = em_oww_models.safe_model_filename(filename or "")
    if fname is None:
        return em_http.error(
            "invalid_filename",
            "Model must be a .onnx file with a simple name "
            "(letters, digits, _ - . only)",
            400,
        )
    if not data:
        return em_http.error("empty_upload", "Uploaded model is empty", 400)
    ids = _device_ids(devices_raw)
    if ids is None:
        return em_http.error("bad_request", "devices must be a JSON list of device ids", 400)

    loop = asyncio.get_running_loop()

    def _known() -> list[str]:
        return [device_id for device_id in ids if db.get_device(device_id) is None]

    unknown = await loop.run_in_executor(None, _known)
    if unknown:
        return em_http.error("unknown_device", "Unknown device id", 400)

    why = await loop.run_in_executor(None, em_oww_check.problem, data)
    if why:
        log.info("internal oww install model refused: %s", fname)
        return em_http.error(
            "invalid_model",
            "This file cannot run as a wake word model.",
            400,
        )

    try:
        path = await loop.run_in_executor(None, _store_model, fname, data)
    except Exception as exc:
        log.info("internal oww install store error: %s", type(exc).__name__)
        return em_http.error("upload_failed", "Could not store the model", 500)

    log.info("internal oww install stored %s for %d devices", fname, len(ids))
    devices = [await _install_one(device_id, path) for device_id in ids]
    return em_http.ok({"model": {"file": fname, "path": path}, "devices": devices})


# ── HV-176: personal wake models (owwExtraModels) ───────────────────────────
#
# oww_install switches a Dot's PRIMARY owwModel. A personal phrase is one of
# the Dot's owwExtraModels, routed by stem by both the controller and the
# Dell, so its file is replaced in place under the same name and the Dots are
# re-synced. No config key is ever written here: the sync installs what
# wanted_models already names, and the config push makes the firmware
# rebuild its scorer (it reloads an extra whose size/mtime changed).

_PREV_SUFFIX = ".prev"
_STATE_TIMEOUT_S = 20.0
_TRUE = ("1", "true", "yes", "on")


def _primary_stems() -> set[str]:
    """Every device's primary wake word stem."""
    out = set()
    for row in db.get_all_devices():
        cfg = db.get_effective_device_config(row["device_id"]) or {}
        stem = em_oww_models.prediction_key((cfg.get("owwModel") or "").strip())
        if stem:
            out.add(stem)
    return out


def _personal_stem(stem: str) -> bool:
    """An enabled catalogue phrase, and no device's primary."""
    entry = em_multiwake.entry_for(stem)
    if entry is None or not entry.enabled:
        return False
    return stem not in _primary_stems()


def _extra_stems(cfg: dict | None) -> list[str]:
    return em_multiwake.stems(em_multiwake.extras_of(cfg))


def _label(device_id: str) -> str:
    row = db.get_device(device_id)
    if row is None:
        return ""
    try:
        return row["label"] or ""
    except (IndexError, KeyError):
        return ""


def _extra_targets(stem: str, ids: list[str] | None) -> tuple[list[tuple[str, str, bool]], bool]:
    """
    ([(device_id, label, lists_stem)], every named id known). Without `ids`,
    every device whose effective config lists the stem in owwExtraModels.
    """
    if ids is not None:
        out = []
        for device_id in ids:
            if db.get_device(device_id) is None:
                return [], False
            cfg = db.get_effective_device_config(device_id) or {}
            out.append((device_id, _label(device_id), stem in _extra_stems(cfg)))
        return out, True
    out = []
    for row in db.get_all_devices():
        device_id = row["device_id"]
        cfg = db.get_effective_device_config(device_id) or {}
        if stem in _extra_stems(cfg):
            out.append((device_id, row["label"] or "", True))
    return out, True


def _copy_atomic(src, dest) -> None:
    """Copy `src` over `dest` through a temp file in dest's directory."""
    fd, tmp_path = tempfile.mkstemp(dir=dest.parent, suffix=".tmp")
    os.close(fd)
    try:
        shutil.copyfile(src, tmp_path)
        os.replace(tmp_path, dest)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _store_extra(fname: str, data: bytes) -> str:
    """Keep the current file as `<file>.prev`, then store the new one."""
    directory = em_oww_models.models_dir()
    directory.mkdir(parents=True, exist_ok=True)
    current = directory / fname
    if current.is_file():
        _copy_atomic(current, directory / (fname + _PREV_SUFFIX))
    return _store_model(fname, data)


def _restore_extra(fname: str) -> str | None:
    """Put `<file>.prev` back as `<file>`; None when there is no .prev.
    The .prev stays, so a repeated rollback lands on the same file."""
    directory = em_oww_models.models_dir()
    prev = directory / (fname + _PREV_SUFFIX)
    if not prev.is_file():
        return None
    dest = directory / fname
    _copy_atomic(prev, dest)
    return str(dest.resolve())


def _file_facts(path: str) -> tuple[str, int]:
    return em_oww_assets.md5_file(path), os.path.getsize(path)


async def _installed_md5(live, fname: str) -> str | None:
    state = await em_oww_sync.device_state(live)
    got = (state.get("installed") or {}).get(fname)
    return got[0] if got else None


async def _extra_one(device_id: str, label: str, lists_stem: bool,
                     fname: str, md5: str) -> dict:
    """Sync one Dot, read the file's md5 back, then push its config."""
    row = {"id": device_id, "label": label, "ok": False, "md5_ok": False}
    if not lists_stem:
        row["stage_failed"] = "not_configured"
        log.info("internal oww extra %s %s: not in its owwExtraModels", device_id, fname)
        return row
    live = em_state.devices.get(device_id)
    if live is None:
        row["stage_failed"] = "offline"
        log.info("internal oww extra %s %s: offline, catches up on connect", device_id, fname)
        return row
    try:
        result = await em_oww_sync.sync(live, device_id)
    except Exception as exc:
        result = {"ok": False, "error": type(exc).__name__}
    if not result.get("ok"):
        row["stage_failed"] = "assets"
        log.info("internal oww extra %s %s: assets failed", device_id, fname)
        return row
    try:
        got = await _installed_md5(live, fname)
    except Exception as exc:
        log.info("internal oww extra %s %s: read-back error %s",
                 device_id, fname, type(exc).__name__)
        row["stage_failed"] = "md5"
        return row
    if got != md5:
        row["stage_failed"] = "md5"
        log.info("internal oww extra %s %s: md5 mismatch", device_id, fname)
        return row
    row["md5_ok"] = True
    try:
        await em_oww_sync.push_config(device_id, live)
    except Exception as exc:
        row["stage_failed"] = "push"
        log.info("internal oww extra %s %s: push error %s",
                 device_id, fname, type(exc).__name__)
        return row
    row["ok"] = True
    log.info("internal oww extra %s %s: ok", device_id, fname)
    return row


async def _post_internal_oww_extra_install(request: web.Request) -> web.Response:
    """
    POST /api/internal/oww_extra_install (HV-176)

    Multipart fields: `model` (.onnx named `<stem>.onnx`), optional `devices`
    (JSON list of ids), or `restore_prev=1` with `stem` (or a `model` part
    whose filename names it) to put `<stem>.onnx.prev` back. Header
    X-EM-Install-Secret. The stem must be an enabled personal phrase in the
    catalogue and no device's primary. Per device the body is
    {id, label, ok, md5_ok, stage_failed?}; never writes a config key.
    """
    refused = _refuse_before_body(request)
    if refused is not None:
        return refused

    err, filename, data, devices_raw, texts = await _form(request, ("stem", "restore_prev"))
    if err is not None:
        return err
    restore = texts.get("restore_prev", "").lower() in _TRUE
    name = filename if filename else texts.get("stem", "")
    if name and not name.endswith(".onnx"):
        name += ".onnx"
    fname = em_oww_models.safe_model_filename(name)
    if fname is None:
        return em_http.error(
            "invalid_filename",
            "Model must be a .onnx file with a simple name "
            "(letters, digits, _ - . only)",
            400,
        )
    stem = em_oww_models.prediction_key(fname)
    if not restore and not data:
        return em_http.error("empty_upload", "Uploaded model is empty", 400)
    ids = None
    if devices_raw is not None:
        ids = _device_ids(devices_raw)
        if ids is None:
            return em_http.error("bad_request", "devices must be a JSON list of device ids", 400)

    loop = asyncio.get_running_loop()
    if not await loop.run_in_executor(None, _personal_stem, stem):
        log.info("internal oww extra refused: %s is not a personal phrase", fname)
        return em_http.error(
            "not_personal",
            "The model name must be an enabled personal wake phrase, not a primary wake word",
            400,
        )
    targets, known = await loop.run_in_executor(None, _extra_targets, stem, ids)
    if not known:
        return em_http.error("unknown_device", "Unknown device id", 400)

    if restore:
        path = await loop.run_in_executor(None, _restore_extra, fname)
        if path is None:
            return em_http.error("no_prev", "No previous model to restore", 404)
        log.info("internal oww extra restored %s.prev for %d devices", fname, len(targets))
    else:
        why = await loop.run_in_executor(None, em_oww_check.problem, data)
        if why:
            log.info("internal oww extra model refused: %s", fname)
            return em_http.error(
                "invalid_model",
                "This file cannot run as a wake word model.",
                400,
            )
        try:
            path = await loop.run_in_executor(None, _store_extra, fname, data)
        except Exception as exc:
            log.info("internal oww extra store error: %s", type(exc).__name__)
            return em_http.error("upload_failed", "Could not store the model", 500)
        log.info("internal oww extra stored %s for %d devices", fname, len(targets))

    md5, size = await loop.run_in_executor(None, _file_facts, path)
    devices = [await _extra_one(device_id, label, lists, fname, md5)
               for device_id, label, lists in targets]
    return em_http.ok({
        "model": {"file": fname, "md5": md5, "size": size},
        "devices": devices,
        "pushed": sum(1 for row in devices if row["ok"]),
        "targets": len(devices),
        "restored": restore,
    })


def _controller_md5s(primaries: list[str]) -> dict:
    """{file: md5} for the primary models in use and each personal stem's
    stored .onnx, as the sync would send them. A file not found is None."""
    resources = em_oww_assets.openwakeword_resources()
    directory = em_oww_models.models_dir()
    out: dict[str, str | None] = {}
    for model in primaries:
        fname = f"{em_oww_models.prediction_key(model)}.onnx"
        if fname in out:
            continue
        src = em_oww_assets.classifier_source(model, resources, directory)
        out[fname] = em_oww_assets.md5_file(src) if src is not None else None
    for entry in em_multiwake.catalogue():
        fname = f"{entry.model}.onnx"
        if fname in out:
            continue
        src = directory / fname
        if src.is_file():
            out[fname] = em_oww_assets.md5_file(src)
    return out


def _state_rows() -> list[dict]:
    rows = []
    for row in db.get_all_devices():
        device_id = row["device_id"]
        cfg = db.get_effective_device_config(device_id) or {}
        rows.append({
            "id": device_id,
            "label": row["label"] or "",
            "owwModel": (cfg.get("owwModel") or "").strip(),
            "extras": em_multiwake.extras_of(cfg),
        })
    return rows


async def _device_listing(device_id: str) -> dict | None:
    """The device's installed {file: (md5, mtime)}, or None when offline,
    unreadable or slower than _STATE_TIMEOUT_S."""
    live = em_state.devices.get(device_id)
    if live is None:
        return None
    try:
        state = await asyncio.wait_for(em_oww_sync.device_state(live), _STATE_TIMEOUT_S)
    except asyncio.TimeoutError:
        log.info("internal oww state %s: timed out", device_id)
        return None
    except Exception as exc:
        log.info("internal oww state %s: read error %s", device_id, type(exc).__name__)
        return None
    return state.get("installed") or {}


async def _get_internal_oww_models_state(request: web.Request) -> web.Response:
    """
    GET /api/internal/oww_models_state (HV-176): read only, for the drift
    check. {"controller": {file: md5}, "devices": [{id, label, connected,
    primary: {file, md5}, extras: [{stem, md5, threshold}]}]}. A device md5
    is null when the Dot is offline or did not answer within
    _STATE_TIMEOUT_S; devices are read concurrently and nothing is synced.
    """
    refused = _refuse_before_body(request)
    if refused is not None:
        return refused

    loop = asyncio.get_running_loop()
    rows = await loop.run_in_executor(None, _state_rows)
    primaries = [r["owwModel"] for r in rows if r["owwModel"]]
    controller = await loop.run_in_executor(None, _controller_md5s, primaries)
    listings = await asyncio.gather(*(_device_listing(r["id"]) for r in rows))

    devices = []
    for r, listing in zip(rows, listings):
        def md5_of(fname, listing=listing):
            got = (listing or {}).get(fname)
            return got[0] if got else None

        primary_file = (f"{em_oww_models.prediction_key(r['owwModel'])}.onnx"
                        if r["owwModel"] else None)
        devices.append({
            "id": r["id"],
            "label": r["label"],
            "connected": r["id"] in em_state.devices,
            "primary": {"file": primary_file,
                        "md5": md5_of(primary_file) if primary_file else None},
            "extras": [{"stem": stem, "md5": md5_of(f"{stem}.onnx"),
                        "threshold": x["threshold"]}
                       for stem, x in zip(em_multiwake.stems(r["extras"]), r["extras"])],
        })
    return em_http.ok({"controller": controller, "devices": devices})


async def _post_internal_led_countdown(request: web.Request) -> web.Response:
    """
    hv-086: Leo hub drives a Dot LED countdown when the Grok path creates a
    kitchen timer (Assist VoiceAssistantTimerEvent may not fire). Same secret
    + HA-network gates as oww_install. Never flashes firmware — controller
    paint only.

    Body JSON: {device_id, action: start|update|cancel, total_sec?, remaining_sec?,
                blink_fraction?, blink_floor_sec?}
    """
    refused = _refuse_before_body(request)
    if refused is not None:
        return refused
    try:
        body = await request.json()
    except Exception:
        return em_http.error("bad_request", "JSON body required", 400)
    if not isinstance(body, dict):
        return em_http.error("bad_request", "JSON object required", 400)
    device_id = str(body.get("device_id") or "").strip()
    action = str(body.get("action") or "").strip().lower()
    if not device_id or len(device_id) > 64:
        return em_http.error("bad_request", "device_id required", 400)
    if action not in ("start", "update", "cancel"):
        return em_http.error("bad_request", "action must be start|update|cancel", 400)

    import em_timers

    device = em_state.devices.get(device_id)
    if device is None:
        return em_http.error("not_found", "device not connected", 404)
    if not device.led_anim_capable:
        return em_http.error("not_supported", "device has no led_anim", 409)

    import em_timerring

    if action == "cancel":
        # HV-142: the hub's finish cancel near the deadline rings the alarm;
        # a ringing alarm keeps its amber ring (voice/button/cap stop it).
        if em_timerring.finish_now(device):
            log.info("timer ring cancel at deadline dev=%s -> finish", device_id[-8:])
            return em_http.ok({"ok": True, "action": "cancel", "device_id": device_id, "finished": True})
        was = em_timerring.cancel(device_id)
        log.info("timer ring cancel dev=%s running=%s", device_id[-8:], was)
        if not em_timerring.alarm_ringing(device):
            await em_offlinering.clear_ring(device)
        return em_http.ok({"ok": True, "action": "cancel", "device_id": device_id})

    total = int(body.get("total_sec") or body.get("total_seconds") or 0)
    left = int(body.get("remaining_sec") or body.get("seconds_left") or 0)
    if left <= 0 and total > 0:
        left = total
    if total <= 0 or left <= 0:
        return em_http.error("bad_request", "total_sec and remaining_sec required", 400)
    kw = {}
    if body.get("blink_fraction") is not None:
        kw["blink_fraction"] = float(body["blink_fraction"])
    if body.get("blink_floor_sec") is not None:
        kw["blink_floor_sec"] = int(body["blink_floor_sec"])
    anim = em_timers.countdown_anim(total, left, **kw)
    # HV-114: remembered so a turn end restores it; flashes blue at the end.
    # Painted exactly as received — never scaled or summed here.
    em_timerring.start(device_id, total, left)
    em_timerring.arm_finish(device)
    await device.send_led_anim(anim)
    return em_http.ok({
        "ok": True,
        "action": action,
        "device_id": device_id,
        "total_sec": total,
        "remaining_sec": left,
    })


async def _post_internal_led_ring(request: web.Request) -> web.Response:
    """
    HV-366: Leo hub reports its upstream down or back. Same gates as
    led_countdown; fleet-wide, so there is no device_id. The ring's rules are
    em_offlinering's.

    Body JSON: {state: offline|normal, ttl_sec?}
    """
    refused = _refuse_before_body(request)
    if refused is not None:
        return refused
    try:
        body = await request.json()
    except Exception:
        return em_http.error("bad_request", "JSON body required", 400)
    if not isinstance(body, dict):
        return em_http.error("bad_request", "JSON object required", 400)
    state = body.get("state")
    state = state.strip().lower() if isinstance(state, str) else ""
    if state not in ("offline", "normal"):
        return em_http.error("bad_request", "state must be offline|normal", 400)
    raw_ttl = body.get("ttl_sec")
    ttl = em_offlinering.clamp_ttl(
        em_offlinering.DEFAULT_TTL_S if raw_ttl is None else raw_ttl)
    if ttl is None:
        return em_http.error("bad_request", "ttl_sec must be a positive number", 400)
    counts = await (em_offlinering.set_offline(ttl) if state == "offline"
                    else em_offlinering.set_normal())
    return em_http.ok({"ok": True, "state": state, "ttl_sec": ttl, **counts})
