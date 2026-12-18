"""
Wake word assets: flush what is installed, repair on the Echo's report
(upstream wilbowes/EchoMuse#1355, ported in HV-260).

Upstream's Dot 3: the connect-time reconcile pushed all nine asset files and
each passed its md5 check. The Echo restarted a minute later and came back
with libonnxruntime.so at 0 bytes (`dlopen failed: file offset ... >= file
size: 0`). It reconnected twice inside the 15-minute debounce, reporting
`degraded` with that error each time, and nothing looked until the user
pressed Install. Even then the Echo needed a restart: a repair that delivers
only the runtime sent no config, and a scorer that failed to start is retried
only on a config push.

Three faults, three guards:

1. md5 reads the page cache. Every verified rename now flushes before and
   after (`em_shell.FLUSH`), including the sync that installs owwExtraModels
   personal classifiers (the nightly HV-176 route goes through it).
2. The debounce outranked the Echo's own report. A `degraded` reason naming a
   wake word file now starts a repair (`em_reconcile.on_degraded`), wired in
   em_controller's listen_state handler (the fork keeps it monolithic).
3. A repair that delivers a file the scorer loads (runtime, shared models) or
   a configured owwExtraModels classifier is followed by the config.

What current firmware reports: shadow.Open's error for the primary
classifier, melspectrogram, embedding and the runtime. A personal classifier
that fails to load is skipped and logged on the Dot, not reported, so its
repair rests on the connect-time reconcile and the nightly drift check; the
config push after it is what guard 3 covers.
"""
import asyncio
import hashlib
import os
import re
import shutil
import subprocess
import time

import pytest

import _oww_stub

_oww_stub.install()

import _sources  # noqa: E402
import em_config_types  # noqa: E402
import em_controller  # noqa: E402 — must follow the stub
import em_db  # noqa: E402
import em_dbwriter  # noqa: E402
import em_events  # noqa: E402
import em_listen  # noqa: E402
import em_multiwake  # noqa: E402
import em_oww_assets  # noqa: E402
import em_oww_sync  # noqa: E402
import em_reconcile  # noqa: E402
import em_shell  # noqa: E402
import em_state  # noqa: E402
import em_tasks  # noqa: E402


@pytest.fixture(autouse=True, scope="module")
def _drop_the_stub():
    yield
    _oww_stub.uninstall()


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# The exact reason upstream's Dot 3 sent, with the path the redactor left alone.
DLOPEN_ZERO = ("shadow: ort: open /data/local/share/echomuse/oww/libonnxruntime.so: "
               "dlopen failed: file offset for the library \"x\" >= file size: 0 >= 0")


# ── 1. Flush around every verified rename ───────────────────────────────────

def _sh(script: str, path: str) -> subprocess.CompletedProcess:
    return subprocess.run(["/bin/sh", "-c", script], env={"PATH": path},
                          capture_output=True, text=True, timeout=10)


def test_flush_prefers_busybox_and_falls_back_to_sync(tmp_path):
    log = tmp_path / "calls"
    for name in ("busybox", "sync"):
        f = tmp_path / name
        f.write_text(f"#!/bin/sh\necho {name} \"$@\" >> {log}\nexit 0\n")
        f.chmod(0o755)
    assert _sh(em_shell.FLUSH, str(tmp_path)).returncode == 0
    assert log.read_text().split("\n")[0] == "busybox sync", log.read_text()

    (tmp_path / "busybox").write_text("#!/bin/sh\nexit 127\n")
    log.unlink()
    assert _sh(em_shell.FLUSH, str(tmp_path)).returncode == 0
    assert "sync" in log.read_text()


def test_flush_never_fails_a_verified_transfer(tmp_path):
    """No busybox and no sync at all: the chain after it must still run."""
    r = _sh(f"{em_shell.FLUSH} && echo AFTER", str(tmp_path))
    assert r.returncode == 0 and "AFTER" in r.stdout


# Each function that promotes a verified file with `mv`. Found through
# _sources so a move of the code does not silently pass this.
PROMOTERS = ("em_shell.stream_file", "em_oww_sync._sync_locked",
             "em_payloads.sync_start_script", "em_payloads.sync_debloat")


def test_every_verified_rename_is_flushed():
    for name in PROMOTERS:
        body = _sources.code_only(_sources.def_source(name))
        moves = [m.start() for m in re.finditer(r"\bmv \{", body)]
        assert moves, f"{name}: no rename found — has the promotion moved?"
        for at in moves:
            assert "FLUSH" in body[at:at + 200], (
                f"{name}: a verified file is renamed into place with no flush "
                f"after it — a reboot inside writeback leaves it at 0 bytes (#1355)")


def test_stream_file_flushes_the_data_before_the_rename():
    """Data first, so a crash can lose the rename but never empty the file."""
    body = _sources.code_only(_sources.def_source("em_shell.stream_file"))
    line = next(l for l in body.splitlines() if "mv {landing} {dest}" in l)
    assert line.index("{FLUSH}") < line.index("mv {landing}"), line
    assert line.rindex("{FLUSH}") > line.index("mv {landing}"), line


def _stream_file_verify_command(**names) -> str:
    """stream_file's verify-and-promote command, taken from its source (the
    one ws.send whose f-string mentions VERIFY_OK) and rendered with `names`,
    so the shell runs exactly what the Echo is sent."""
    import ast
    import textwrap
    tree = ast.parse(textwrap.dedent(_sources.def_source("em_shell.stream_file")))
    sends = [n for n in ast.walk(tree)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr == "send" and n.args
             and "VERIFY_OK" in ast.unparse(n.args[0])]
    assert len(sends) == 1, "stream_file's verify command has moved"
    expr = ast.Expression(sends[0].args[0])
    return eval(compile(expr, "<stream_file verify>", "eval"),
                {"FLUSH": em_shell.FLUSH}, dict(names))


def _verify_bin(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    (bin_dir / "busybox").write_text(
        "#!/bin/sh\n"
        f"if [ \"$1\" = sync ]; then echo sync >> {calls}; exit 0; fi\n"
        "exec \"$@\"\n")
    (bin_dir / "busybox").chmod(0o755)
    for tool in ("md5sum", "mv", "rm"):
        os.symlink(shutil.which(tool), bin_dir / tool)
    return bin_dir, calls


def test_stream_file_reports_verify_ok_only_when_the_rename_succeeds(tmp_path):
    """A verified file whose `mv` fails was never installed: VERIFY_OK must
    not be printed, or stream_file reports success for a file not in place.
    `mv ... && FLUSH; echo VERIFY_OK` printed it either way (HV-260 review)."""
    bin_dir, calls = _verify_bin(tmp_path)
    payload = b"libonnxruntime"
    want = hashlib.md5(payload).hexdigest()

    # mv fails: the destination's directory does not exist.
    part = tmp_path / "a.so.part"
    part.write_bytes(payload)
    dest = tmp_path / "missing_dir" / "a.so"
    cmd = _stream_file_verify_command(md5_cmd="busybox md5sum", landing=part,
                                      dest=dest, want=want)
    r = _sh(cmd, str(bin_dir))
    assert "VERIFY_OK" not in r.stdout, r
    assert "VERIFY_BAD" not in r.stdout, r
    assert not dest.exists() and part.exists()

    # mv succeeds: the file is in place, flushed before and after, and OK.
    calls.unlink(missing_ok=True)
    dest = tmp_path / "a.so"
    cmd = _stream_file_verify_command(md5_cmd="busybox md5sum", landing=part,
                                      dest=dest, want=want)
    r = _sh(cmd, str(bin_dir))
    assert "VERIFY_OK" in r.stdout, r
    assert dest.read_bytes() == payload and not part.exists()
    assert calls.read_text().split() == ["sync", "sync"]

    # md5 mismatch: VERIFY_BAD, the .part removed, dest untouched.
    part.write_bytes(b"truncated")
    cmd = _stream_file_verify_command(md5_cmd="busybox md5sum", landing=part,
                                      dest=dest, want=want)
    r = _sh(cmd, str(bin_dir))
    assert "VERIFY_OK" not in r.stdout and "VERIFY_BAD:" in r.stdout, r
    assert not part.exists() and dest.read_bytes() == payload


def test_the_promotion_runs_in_a_real_shell_and_flushes(tmp_path):
    """_sync_locked's promote command, executed: the file lands, the flush
    runs after the rename, and OK is still printed."""
    body = _sources.def_source("em_oww_sync._sync_locked")
    assert "{em_shell.FLUSH} && echo OK" in body
    calls = tmp_path / "calls"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "busybox").write_text(
        "#!/bin/sh\n"
        f"if [ \"$1\" = sync ]; then echo sync >> {calls}; exit 0; fi\n"
        "exec \"$@\"\n")
    (bin_dir / "busybox").chmod(0o755)
    import os
    import shutil
    for tool in ("md5sum", "cut", "mv", "chmod", "rm"):
        os.symlink(shutil.which(tool), bin_dir / tool)
    part, dest = tmp_path / "x.onnx.part", tmp_path / "x.onnx"
    part.write_bytes(b"model")
    import hashlib
    md5 = hashlib.md5(b"model").hexdigest()
    cmd = (f'GOT=$(busybox md5sum {part} | busybox cut -d" " -f1); '
           f'if [ "$GOT" = "{md5}" ]; then mv {part} {dest} && '
           f'chmod 644 {dest} && {em_shell.FLUSH} && echo OK; '
           f'else rm -f {part}; echo "BAD:$GOT"; fi')
    r = _sh(cmd, str(bin_dir))
    assert "OK" in r.stdout, r
    assert dest.read_bytes() == b"model" and not part.exists()
    assert calls.read_text().strip() == "sync"


def test_extra_model_installs_go_through_the_flushed_sync():
    """owwExtraModels (HV-63/HV-176) have no promoter of their own: the
    nightly install route and the held-extras catch-up both use
    em_oww_sync.sync, whose promotion is flushed above."""
    for name in ("em_routes_internal._extra_one", "em_oww_sync.install_extras_then_push"):
        body = _sources.code_only(_sources.def_source(name))
        assert "sync(live, device_id)" in body, name
        assert "mv " not in body, f"{name} promotes a file itself — flush it (#1355)"


# ── 2. The Echo's report outranks the debounce ──────────────────────────────

def test_asset_fault_reasons_match_what_shadow_open_returns():
    assert em_oww_assets.is_asset_fault(DLOPEN_ZERO)
    assert em_oww_assets.is_asset_fault(
        "shadow: melspectrogram model not installed at "
        "/data/local/share/echomuse/oww/melspectrogram.onnx")
    assert em_oww_assets.is_asset_fault(
        "shadow: classifier model not installed at /x/hey_jarvis_v0.1.onnx")
    assert em_oww_assets.is_asset_fault("shadow: ort: create session: bad model")
    # The config's problem, not the files'.
    assert not em_oww_assets.is_asset_fault("shadow: no wake word model configured")
    for other in ("", None, "mic unavailable", "wake word off"):
        assert not em_oww_assets.is_asset_fault(other)


def test_the_format_strings_are_still_the_firmwares():
    go = (_sources.CONTROLLER.parent /
          "device/internal/wakeword/shadow/open.go").read_text()
    assert '"shadow: %s not installed at %s"' in go
    assert '"shadow: no wake word model configured"' in go
    assert '"shadow: %w"' in go


class Live:
    android_userspace = False


async def _noop(*a, **k):
    return None


def _fresh(monkeypatch, device_id="D", live=None):
    monkeypatch.setattr(em_reconcile, "stamps", {})
    monkeypatch.setattr(em_reconcile, "connecting", set())
    monkeypatch.setattr(em_reconcile, "owed", set())
    monkeypatch.setattr(em_reconcile, "repairing", set())
    monkeypatch.setattr(em_reconcile, "reported", {})
    monkeypatch.setattr(em_state, "devices", {device_id: live or Live()})
    repairs = []

    async def reconcile(device_id, live):
        repairs.append(device_id)
        return True
    monkeypatch.setattr(em_oww_sync, "reconcile", reconcile)
    return repairs


def _spawn_inline(monkeypatch):
    spawned = []

    def spawn(coro, name=None):
        spawned.append(coro)
    monkeypatch.setattr(em_tasks, "spawn", spawn)
    return spawned


def test_a_report_inside_the_debounce_repairs_now(monkeypatch):
    """The #1355 sequence: a finished run, then the report minutes later."""
    repairs = _fresh(monkeypatch)
    spawned = _spawn_inline(monkeypatch)
    em_reconcile.stamps["D"] = time.monotonic()   # debounce held

    em_reconcile.on_degraded("D", Live(), DLOPEN_ZERO)
    assert len(spawned) == 1
    _run(spawned[0])
    assert repairs == ["D"]
    assert em_reconcile.repairing == set()


def test_other_degraded_reasons_start_nothing(monkeypatch):
    _fresh(monkeypatch)
    spawned = _spawn_inline(monkeypatch)
    em_reconcile.on_degraded("D", Live(), "shadow: no wake word model configured")
    em_reconcile.on_degraded("D", Live(), "")
    em_reconcile.on_degraded("D", Live(), None)
    assert spawned == []


def test_report_driven_repairs_are_rate_limited(monkeypatch):
    """An Echo that cannot be fixed (a full /data) must not push on every redial."""
    _fresh(monkeypatch)
    spawned = _spawn_inline(monkeypatch)
    em_reconcile.on_degraded("D", Live(), DLOPEN_ZERO)
    em_reconcile.on_degraded("D", Live(), DLOPEN_ZERO)
    assert len(spawned) == 1
    em_reconcile.reported["D"] -= em_reconcile.RETRY_S + 1
    em_reconcile.on_degraded("D", Live(), DLOPEN_ZERO)
    assert len(spawned) == 2
    for c in spawned:
        c.close()


def test_a_repair_in_flight_is_not_started_twice(monkeypatch):
    _fresh(monkeypatch)
    spawned = _spawn_inline(monkeypatch)
    em_reconcile.repairing.add("D")
    em_reconcile.on_degraded("D", Live(), DLOPEN_ZERO)
    assert spawned == []
    assert em_reconcile.in_flight("D")


def test_a_failed_repair_is_logged_not_raised(monkeypatch):
    _fresh(monkeypatch)

    async def boom(device_id, live):
        raise RuntimeError("shell plane gone")
    monkeypatch.setattr(em_oww_sync, "reconcile", boom)
    _run(em_reconcile._repair_assets("D", Live()))
    assert em_reconcile.repairing == set()


def test_a_report_during_connect_is_left_to_it_when_its_steps_run(monkeypatch):
    """A first connect reports degraded before its assets land: one install."""
    live = Live()
    repairs = _fresh(monkeypatch, live=live)
    spawned = _spawn_inline(monkeypatch)

    async def steps(device_id, live):
        em_reconcile.on_degraded(device_id, live, DLOPEN_ZERO)   # arrives mid-run
        assert em_reconcile.in_flight(device_id)
        await em_oww_sync.reconcile(device_id, live)
        return True
    monkeypatch.setattr(em_reconcile, "_reconcile_payloads", steps)
    monkeypatch.setattr(em_reconcile, "_collect_crash_log", _noop)
    monkeypatch.setattr(em_reconcile.em_emos_ota, "status_on_connect", _noop)

    _run(em_reconcile.on_connect("D", live))
    assert repairs == ["D"], "the connect's own run repairs; no second install"
    assert spawned == [] and em_reconcile.owed == set()


def test_a_report_during_a_debounced_connect_repairs_at_its_end(monkeypatch):
    """The second reconnect: debounce held, crash-log check in flight, report lands."""
    live = Live()
    repairs = _fresh(monkeypatch, live=live)
    _spawn_inline(monkeypatch)
    em_reconcile.stamps["D"] = time.monotonic()

    async def crash_log(live, device_id):
        em_reconcile.on_degraded(device_id, live, DLOPEN_ZERO)
    monkeypatch.setattr(em_reconcile, "_collect_crash_log", crash_log)
    monkeypatch.setattr(em_reconcile.em_emos_ota, "status_on_connect", _noop)

    _run(em_reconcile.on_connect("D", live))
    assert repairs == ["D"]
    assert em_reconcile.owed == set() and em_reconcile.connecting == set()


def test_forget_clears_the_report_state(monkeypatch):
    _fresh(monkeypatch)
    em_reconcile.reported["D"] = time.monotonic()
    em_reconcile.owed.add("D")
    em_reconcile.forget("D")
    assert "D" not in em_reconcile.reported and "D" not in em_reconcile.owed


def _listen_device():
    dev = em_controller.Device("D", "192.0.2.1", ["mic", "oww_shadow", "oww_trigger",
                                                  em_listen.CAPABILITY], None)
    dev.oww_on_device = "on"
    return dev


def test_the_listen_state_handler_hands_degraded_to_the_reconcile(monkeypatch):
    seen = []
    monkeypatch.setattr(em_reconcile, "on_degraded",
                        lambda d, live, reason: seen.append((d, live, reason)))
    monkeypatch.setattr(em_dbwriter, "submit", lambda *a, **k: None)
    dev = _listen_device()
    _run(em_controller._on_listen_state(
        dev, {"type": "listen_state", "state": "degraded", "reason": DLOPEN_ZERO}))
    assert seen == [("D", dev, DLOPEN_ZERO)]

    # Only on the transition: a repeat of the same report starts nothing new.
    _run(em_controller._on_listen_state(
        dev, {"type": "listen_state", "state": "degraded", "reason": DLOPEN_ZERO}))
    assert len(seen) == 1


def test_a_healthy_listen_state_starts_no_repair(monkeypatch):
    seen = []
    monkeypatch.setattr(em_reconcile, "on_degraded",
                        lambda *a: seen.append(a))
    monkeypatch.setattr(em_dbwriter, "submit", lambda *a, **k: None)
    _run(em_controller._on_listen_state(
        _listen_device(), {"type": "listen_state", "state": "local", "reason": ""}))
    assert seen == []


# ── 3. A repair that delivers what the scorer loads is followed by the config ─

GROK = {"model": "hey_grok", "threshold": 0.6, "personal": True}


class ReconcileLive:
    oww_shadow_capable = True
    mic_capable = True

    def __init__(self):
        self.sent = []

    async def send_control(self, msg):
        self.sent.append(msg)


def _reconcile_with(monkeypatch, pushed, extras=()):
    live = ReconcileLive()
    effective = {"owwOnDevice": "on", "owwModel": "hey_jarvis"}
    if extras:
        effective["owwExtraModels"] = list(extras)
    monkeypatch.setattr(em_state, "devices", {"D": live})
    monkeypatch.setattr(em_db, "get_effective_device_config", lambda d: dict(effective))
    monkeypatch.setattr(em_config_types, "well_typed", lambda d, c: dict(c))
    monkeypatch.setattr(em_oww_sync, "wanted_models", lambda d: ["hey_jarvis"])
    # The Echo was already sent this extras list, so would_change is False:
    # only the delivered file can owe the push.
    monkeypatch.setattr(em_multiwake, "would_change", lambda d, c: False)
    monkeypatch.setattr(em_multiwake, "note_inventory", lambda *a, **k: None)
    monkeypatch.setattr(em_multiwake, "prepare_push",
                        lambda d, live, c, catch_up=True: dict(c))
    monkeypatch.setattr(em_events, "push_log", _noop)

    async def device_state(live):
        return {"installed": {}, "free_mb": 500}
    monkeypatch.setattr(em_oww_sync, "device_state", device_state)
    # The primary classifier is present, so the action is "repair", not
    # "deaf": the #1355 case, where only the runtime had gone.
    monkeypatch.setattr(em_oww_assets, "missing_selected_classifier", lambda d, i: None)
    monkeypatch.setattr(em_oww_assets, "missing_assets", lambda d, i: list(pushed))

    async def sync(live, device_id, progress=None):
        return {"ok": True, "pushed": list(pushed), "pruned": []}
    monkeypatch.setattr(em_oww_sync, "sync", sync)
    assert _run(em_oww_sync.reconcile("D", live)) is True
    return live


def test_a_repaired_runtime_is_followed_by_the_config(monkeypatch):
    live = _reconcile_with(monkeypatch, [em_oww_assets.RUNTIME_NAME])
    assert [m["type"] for m in live.sent] == ["config"], (
        "the Echo retries a failed scorer only on a config push (#1355)")


@pytest.mark.parametrize("name", em_oww_assets.SHARED_NAMES)
def test_a_repaired_feature_model_is_followed_by_the_config(monkeypatch, name):
    live = _reconcile_with(monkeypatch, [name])
    assert [m["type"] for m in live.sent] == ["config"]


def test_scorer_names_are_the_runtime_and_the_shared_models():
    assert em_oww_assets.SCORER_NAMES == {
        em_oww_assets.RUNTIME_NAME, "melspectrogram.onnx", "embedding_model.onnx"}


def test_an_unselected_classifier_needs_no_config(monkeypatch):
    live = _reconcile_with(monkeypatch, ["alexa_v0.1.onnx"])
    assert live.sent == []


def test_a_repaired_extra_classifier_is_followed_by_the_config(monkeypatch):
    """A personal phrase's classifier re-delivered in place (Hey Grok): the
    Echo was already sent the list, so only the push reloads it."""
    live = _reconcile_with(monkeypatch, ["hey_grok.onnx"], extras=[GROK])
    assert [m["type"] for m in live.sent] == ["config"]
    assert live.sent[0]["owwExtraModels"] == [GROK]


def test_a_classifier_not_in_the_extras_list_needs_no_config(monkeypatch):
    live = _reconcile_with(monkeypatch, ["hey_princess_mermaid.onnx"], extras=[GROK])
    assert live.sent == []


def test_extra_classifier_names_follow_the_prediction_key():
    assert em_oww_sync.extra_classifier_names({"owwExtraModels": [
        GROK, {"model": "hey_princess_mermaid.onnx", "threshold": 0.5, "personal": True},
    ]}) == {"hey_grok.onnx", "hey_princess_mermaid.onnx"}
    assert em_oww_sync.extra_classifier_names({}) == set()
    assert em_oww_sync.extra_classifier_names({"owwExtraModels": "junk"}) == set()
