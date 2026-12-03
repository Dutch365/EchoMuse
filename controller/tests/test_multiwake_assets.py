"""
HV-63: the extra wake phrases' files.

Every model a pushed config lists is on the Echo at the controller's md5, the
active extras are never evicted by the four leftover slots, and an Echo that
was offline when the list changed is caught up on its next connect.
"""

import asyncio
from pathlib import Path

import pytest

import _oww_stub

_oww_stub.install()
try:
    import em_oww_sync
    import em_device_config
finally:
    _oww_stub.uninstall()

import em_events  # noqa: E402
import em_multiwake as M  # noqa: E402
import em_oww_assets as A  # noqa: E402
import em_state  # noqa: E402

MERMAID = {"model": "hey_princess_mermaid", "threshold": 0.65, "personal": True}
GROK = {"model": "/app/data/oww_models/hey_grok.onnx", "threshold": 0.7, "personal": True}


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(M, "_pushed", {})
    monkeypatch.setattr(M, "_ready", {})
    monkeypatch.setattr(M, "_attempted", {})

    async def push_log(*a, **k):
        pass
    monkeypatch.setattr(em_events, "push_log", push_log)


class Live:
    oww_shadow_capable = True
    mic_capable = True
    android_userspace = False
    oww_model = "hey_leo_v6"
    oww_on_device = "on"
    led_anim_capable = False
    capabilities = ["oww_shadow", "oww_trigger", "oww_extras", "mic"]

    def __init__(self):
        self.sent = []

    async def send_control(self, msg):
        self.sent.append(msg)


# ── Which models a device should carry ───────────────────────────────────────

def test_wanted_models_adds_the_extras_after_the_selected_one(monkeypatch):
    monkeypatch.setattr(em_oww_sync.db, "get_effective_device_config", lambda d: {
        "owwModel": "hey_leo_v6", "owwExtraModels": [MERMAID, GROK]})
    assert em_oww_sync.wanted_models("D") == [
        "hey_leo_v6", "hey_princess_mermaid", "/app/data/oww_models/hey_grok.onnx"]


def test_wanted_models_without_extras_is_unchanged(monkeypatch):
    monkeypatch.setattr(em_oww_sync.db, "get_effective_device_config", lambda d: {
        "owwModel": "hey_leo_v6", "owwExtraModels": []})
    assert em_oww_sync.wanted_models("D") == ["hey_leo_v6"]


def _asset(name, md5="x", kind="classifier"):
    return A.Asset(name, Path("/dev/null"), md5, 1, kind)


def test_active_extras_are_pinned_against_the_leftover_slots():
    # Hey Leo, two personal phrases, and six nightly candidates newer than
    # all of them: the slots keep four leftovers, and evict only those.
    desired = [_asset("hey_leo_v6.onnx"), _asset("hey_princess_mermaid.onnx"),
               _asset("hey_grok.onnx")]
    actual = {"hey_leo_v6.onnx": ("x", 1), "hey_princess_mermaid.onnx": ("x", 2),
              "hey_grok.onnx": ("x", 3)}
    for i in range(6):
        actual[f"hey_leo_candidate_{i}.onnx"] = ("y", 100 + i)
    plan = A.plan_sync(desired, actual)
    assert plan.push == []
    assert len(plan.prune) == 2
    assert not {"hey_leo_v6.onnx", "hey_princess_mermaid.onnx", "hey_grok.onnx"} & set(plan.prune)
    assert set(plan.prune) == {"hey_leo_candidate_0.onnx", "hey_leo_candidate_1.onnx"}


def test_an_extra_the_device_lacks_is_pushed():
    desired = [_asset("hey_leo_v6.onnx"), _asset("hey_princess_mermaid.onnx", "m")]
    plan = A.plan_sync(desired, {"hey_leo_v6.onnx": ("x", 1)})
    assert [a.name for a in plan.push] == ["hey_princess_mermaid.onnx"]


# ── Reconcile: the offline catch-up ──────────────────────────────────────────

def _reconcile_env(monkeypatch, live, installed, sync_result=None, extras=(MERMAID,)):
    cfg = {"owwOnDevice": "on", "owwModel": "hey_leo_v6", "owwExtraModels": list(extras)}
    monkeypatch.setattr(em_oww_sync.db, "get_effective_device_config", lambda d: dict(cfg))
    desired = [_asset("hey_leo_v6.onnx", "leo"), _asset("hey_princess_mermaid.onnx", "pm")]
    monkeypatch.setattr(em_oww_sync.em_oww_assets, "desired_assets", lambda models: (desired, []))

    async def device_state(live):
        return {"installed": installed, "free_mb": 500}
    monkeypatch.setattr(em_oww_sync, "device_state", device_state)
    synced = []

    async def sync(live, device_id):
        synced.append(device_id)
        if sync_result and sync_result.get("ok"):
            M.note_present(device_id, ["hey_leo_v6", "hey_princess_mermaid"])
        return sync_result or {"ok": True, "pushed": []}
    monkeypatch.setattr(em_oww_sync, "sync", sync)
    monkeypatch.setattr(em_state, "devices", {"D": live})
    return synced


def test_a_device_that_connected_with_an_extra_held_is_sent_it_once_seen(monkeypatch):
    live = Live()
    _reconcile_env(monkeypatch, live, {"hey_leo_v6.onnx": ("leo", 1),
                                       "hey_princess_mermaid.onnx": ("pm", 2)})
    # The connect push could not list it: nothing was known yet.
    M.hold_extras("D", {"owwExtraModels": [MERMAID]})
    assert M.pushed("D") == []
    assert _run(em_oww_sync.reconcile("D", live)) is True
    configs = [m for m in live.sent if m.get("type") == "config"]
    assert len(configs) == 1 and configs[0]["owwExtraModels"] == [MERMAID]


def test_nothing_to_do_stays_quiet(monkeypatch):
    live = Live()
    _reconcile_env(monkeypatch, live, {"hey_leo_v6.onnx": ("leo", 1),
                                       "hey_princess_mermaid.onnx": ("pm", 2)})
    M.note_present("D", ["hey_princess_mermaid"])
    M.hold_extras("D", {"owwExtraModels": [MERMAID]})
    assert _run(em_oww_sync.reconcile("D", live)) is True
    assert live.sent == []


def test_a_missing_extra_is_installed_then_listed(monkeypatch):
    live = Live()
    synced = _reconcile_env(monkeypatch, live, {"hey_leo_v6.onnx": ("leo", 1)},
                            sync_result={"ok": True, "pushed": ["hey_princess_mermaid.onnx"]})
    M.hold_extras("D", {"owwExtraModels": [MERMAID]})
    assert _run(em_oww_sync.reconcile("D", live)) is True
    assert synced == ["D"]
    configs = [m for m in live.sent if m.get("type") == "config"]
    assert configs and configs[-1]["owwExtraModels"] == [MERMAID]


def test_an_extra_at_the_wrong_md5_is_never_listed(monkeypatch):
    live = Live()
    _reconcile_env(monkeypatch, live, {"hey_leo_v6.onnx": ("leo", 1),
                                       "hey_princess_mermaid.onnx": ("retrained", 2)},
                   sync_result={"ok": False, "error": "md5 mismatch"})
    M.hold_extras("D", {"owwExtraModels": [MERMAID]})
    assert _run(em_oww_sync.reconcile("D", live)) is False
    assert not [m for m in live.sent if m.get("owwExtraModels")]
    assert M.pushed("D") == []


# ── Install before switch on a config save ───────────────────────────────────

def test_a_saved_list_holds_the_new_extra_and_installs_it(monkeypatch):
    live = Live()
    monkeypatch.setattr(em_state, "devices", {"D": live})
    started = []

    async def install(device_id, held):
        started.append(held)
    monkeypatch.setattr(em_oww_sync, "install_extras_then_push", install)

    async def noop(*a, **k):
        return None
    monkeypatch.setattr(em_device_config.em_esphome, "update_oww_model", noop)
    M.note_present("D", ["hey_princess_mermaid"])

    async def go():
        await em_device_config.apply_live_config("D", live, {
            "owwModel": "hey_leo_v6", "owwExtraModels": [MERMAID, GROK]})
        await asyncio.sleep(0)
    _run(go())
    configs = [m for m in live.sent if m.get("type") == "config"]
    assert configs[0]["owwExtraModels"] == [MERMAID], "the ready extra goes now, the new one waits"
    assert started == [["hey_grok"]]


def test_install_extras_then_push_sends_the_list_after_the_install(monkeypatch):
    live = Live()
    monkeypatch.setattr(em_state, "devices", {"D": live})
    monkeypatch.setattr(em_oww_sync.db, "get_effective_device_config", lambda d: {
        "owwModel": "hey_leo_v6", "owwExtraModels": [GROK]})

    async def sync(live, device_id):
        M.note_present(device_id, ["hey_grok"])
        return {"ok": True, "pushed": ["hey_grok.onnx"]}
    monkeypatch.setattr(em_oww_sync, "sync", sync)
    _run(em_oww_sync.install_extras_then_push("D", ["hey_grok"]))
    assert live.sent[-1]["owwExtraModels"] == [GROK]


def test_a_failed_install_leaves_the_extra_off(monkeypatch):
    live = Live()
    monkeypatch.setattr(em_state, "devices", {"D": live})

    async def sync(live, device_id):
        return {"ok": False, "error": "no space"}
    monkeypatch.setattr(em_oww_sync, "sync", sync)
    _run(em_oww_sync.install_extras_then_push("D", ["hey_grok"]))
    assert live.sent == []


def test_every_full_push_goes_through_prepare_push():
    """The connect push, the live save, the install paths and the reconcile:
    a push that skipped the hold would list an extra the Echo may not have."""
    import _sources
    for name in ("handle_control", "apply_live_config", "install_then_switch",
                 "em_oww_sync.push_config", "em_oww_sync.reconcile"):
        assert "em_multiwake.prepare_push(" in _sources.def_source(name), name
