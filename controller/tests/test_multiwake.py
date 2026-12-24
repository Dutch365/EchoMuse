"""
HV-63: more than one wake phrase per Echo (em_multiwake).

The catalogue, what one wake was, one arbiter per phrase, and the extras'
install-before-switch. The private wake path that uses all of it is driven
end to end in test_personal_wake_turn.py.
"""

import asyncio

import pytest

import em_arbiter
import em_config_types
import em_multiwake as M
import em_oww_assets
import em_state

CONTRACT = """[
  {"id":"princess_mermaid","phrase":"hey princess mermaid","person":"caycay","voice":"zagan","persona":"zagan","model":"hey_princess_mermaid","threshold":0.65,"enabled":true},
  {"id":"wing_nut","phrase":"hey wing nut","person":"ryerye","voice":"ara","persona":null,"model":"hey_wing_nut","threshold":0.65,"enabled":true},
  {"id":"hey_grok","phrase":"hey grok","person":"dad","voice":"leo","persona":null,"model":"hey_grok","threshold":0.65,"enabled":true,"fallback":{"phrase":"hey grok bot","model":"hey_grok_bot"}},
  {"id":"lucas","phrase":null,"person":"lucas","voice":null,"persona":null,"model":null,"enabled":false,"note":"slot only"}
]"""

MERMAID = {"model": "hey_princess_mermaid", "threshold": 0.65, "personal": True}
GROK = {"model": "/app/data/oww_models/hey_grok.onnx", "threshold": 0.7, "personal": True}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(M, "_catalogue", M.parse_catalogue(CONTRACT))
    monkeypatch.setattr(M, "_pushed", {})
    monkeypatch.setattr(M, "_ready", {})
    monkeypatch.setattr(M, "_arbiters", {})
    monkeypatch.setattr(M, "_attempted", {})
    monkeypatch.setattr(em_state, "wake_arbiter", em_arbiter.WakeArbiter())


# ── The catalogue ────────────────────────────────────────────────────────────

def test_the_contract_catalogue_parses_and_the_empty_slot_is_skipped():
    cat = M.parse_catalogue(CONTRACT)
    assert [(p.id, p.phrase, p.model, p.person) for p in cat] == [
        ("princess_mermaid", "hey princess mermaid", "hey_princess_mermaid", "caycay"),
        ("wing_nut", "hey wing nut", "hey_wing_nut", "ryerye"),
        ("hey_grok", "hey grok", "hey_grok", "dad"),
    ]
    assert all(p.enabled for p in cat)


@pytest.mark.parametrize("raw", ["", None, "not json", "{}", '"x"', "[1, 2]",
                                 '[{"model": "m"}]', '[{"phrase": "p"}]'])
def test_a_bad_catalogue_names_nothing_and_never_raises(raw):
    assert M.parse_catalogue(raw) == []


def test_catalogue_phrases_are_lowercase_and_models_are_stems():
    (p,) = M.parse_catalogue('[{"phrase": "  Hey  Princess Mermaid ", '
                             '"model": "/x/hey_princess_mermaid.onnx", "enabled": false}]')
    assert p.phrase == "hey princess mermaid"
    assert p.model == "hey_princess_mermaid"
    assert p.enabled is False


def test_the_catalogue_is_read_from_the_option_env(monkeypatch):
    monkeypatch.setattr(M, "_catalogue", None)
    monkeypatch.setenv(M.ENV_CATALOGUE, CONTRACT)
    assert M.entry_for("hey_wing_nut").phrase == "hey wing nut"
    monkeypatch.setattr(M, "_catalogue", None)
    monkeypatch.delenv(M.ENV_CATALOGUE)
    assert M.catalogue() == []


# ── owwExtraModels ───────────────────────────────────────────────────────────

def test_extras_of_normalises_and_refuses_a_bad_list():
    assert M.extras_of({}) == []
    assert M.extras_of({"owwExtraModels": []}) == []
    assert M.extras_of({"owwExtraModels": [MERMAID, GROK]}) == [MERMAID, GROK]
    # One bad entry and the whole value is not used (it would fail the
    # device's decode too).
    assert M.extras_of({"owwExtraModels": [MERMAID, {"model": "x"}]}) == []
    assert M.MAX_EXTRAS == em_config_types.MAX_EXTRA_MODELS == 4


def test_the_default_is_an_empty_list_of_the_right_kind():
    import em_db
    assert em_db.DEFAULT_DEVICE_CONFIG["owwExtraModels"] == []
    assert em_config_types.KINDS["owwExtraModels"] == em_config_types.EXTRA_MODELS


# ── What one wake was ────────────────────────────────────────────────────────

def test_no_model_is_the_primary_as_old_firmware_sends_it():
    w = M.classify("kitchen", "hey_leo_v6", None)
    assert w.primary and not w.personal and w.allowed
    assert w.model == "hey_leo_v6" and w.arb_key == ""


def test_the_primarys_own_stem_is_the_primary_including_a_path():
    w = M.classify("kitchen", "/app/data/oww_models/hey_leo_v6.onnx", "hey_leo_v6")
    assert w.primary and w.model == "hey_leo_v6"


def test_a_pushed_personal_extra():
    M._pushed["kitchen"] = [MERMAID, GROK]
    w = M.classify("kitchen", "hey_leo_v6", "hey_princess_mermaid")
    assert (w.primary, w.personal, w.phrase, w.threshold, w.allowed) == \
        (False, True, "hey princess mermaid", 0.65, True)
    assert w.arb_key == "hey princess mermaid"
    g = M.classify("kitchen", "hey_leo_v6", "hey_grok")
    assert g.phrase == "hey grok" and g.threshold == 0.7


def test_a_catalogue_phrase_is_personal_even_when_listed_as_not():
    M._pushed["kitchen"] = [{"model": "hey_wing_nut", "threshold": 0.6, "personal": False}]
    assert M.classify("kitchen", "hey_leo_v6", "hey_wing_nut").personal is True


def test_a_non_personal_extra_without_a_catalogue_entry():
    M._pushed["kitchen"] = [{"model": "hey_computer", "threshold": 0.6, "personal": False}]
    w = M.classify("kitchen", "hey_leo_v6", "hey_computer")
    assert not w.primary and not w.personal and w.allowed and w.phrase == ""
    assert w.arb_key == "hey_computer"


def test_a_model_never_pushed_is_not_allowed():
    # A push in flight, or a controller restart: never served on a guess.
    w = M.classify("kitchen", "hey_leo_v6", "hey_princess_mermaid")
    assert not w.allowed and w.personal
    M._pushed["office"] = [MERMAID]
    assert not M.classify("kitchen", "hey_leo_v6", "hey_princess_mermaid").allowed


def test_a_disabled_catalogue_entry_is_not_allowed(monkeypatch):
    monkeypatch.setattr(M, "_catalogue", M.parse_catalogue(
        '[{"phrase": "hey grok", "model": "hey_grok", "enabled": false}]'))
    M._pushed["kitchen"] = [GROK]
    assert M.classify("kitchen", "hey_leo_v6", "hey_grok").allowed is False


def test_arb_score_is_raw_for_the_primary_and_relative_for_an_extra():
    M._pushed["kitchen"] = [MERMAID]
    leo = M.classify("kitchen", "hey_leo_v6", None)
    mermaid = M.classify("kitchen", "hey_leo_v6", "hey_princess_mermaid")
    assert M.arb_score(leo, 0.9, 0.5) == 0.9
    assert M.arb_score(mermaid, 0.78, 0.65) == pytest.approx(1.2)
    assert M.arb_score(mermaid, 0.78, None) == pytest.approx(1.2)  # its own bar
    assert M.arb_score(mermaid, None, 0.65) is None
    # HV-389: cleared at the barge bar on an Echo that is playing, it is still
    # compared on its own bar, as the idle Echo beside it is.
    assert M.arb_score(mermaid, 0.78, 0.25) == pytest.approx(1.2)


def test_the_wake_record_names_the_model_that_fired():
    M._pushed["kitchen"] = [MERMAID]
    leo = M.classify("kitchen", "hey_leo_v6", None)
    assert M.wake_record(leo, 0.91234, 0.5, 0.0012345) == {
        "model": "hey_leo_v6", "score": 0.9123, "threshold": 0.5,
        "noise_floor": 0.00123}
    rec = M.wake_record(M.classify("kitchen", "hey_leo_v6", "hey_princess_mermaid"),
                        0.7, 0.65, 0.001)
    assert rec["model"] == "hey_princess_mermaid"
    assert rec["phrase"] == "hey princess mermaid" and rec["personal"] is True


def test_ha_phrase_is_the_phrase_that_fired():
    assert M.ha_phrase(None, "hey leo") == "hey leo"
    assert M.ha_phrase({"model": "hey_leo_v6"}, "hey leo") == "hey leo"
    assert M.ha_phrase({"phrase": "hey princess mermaid"}, "hey leo") == "hey princess mermaid"
    assert M.ha_phrase({"phrase": ""}, "hey leo") == "hey leo"


# ── One arbiter per phrase ───────────────────────────────────────────────────

def test_the_primary_keeps_the_fleet_arbiter_and_each_phrase_has_its_own():
    assert M.arbiter("") is em_state.wake_arbiter
    a = M.arbiter("hey princess mermaid")
    assert a is M.arbiter("hey princess mermaid")
    assert a is not em_state.wake_arbiter
    assert a is not M.arbiter("hey grok")


def test_a_hey_leo_in_one_room_never_cancels_a_personal_wake_in_another():
    async def go():
        leo = M.arbiter("").claim("kitchen", 0.7)
        mermaid = M.arbiter("hey princess mermaid").claim("girls_room", 0.7)
        # A second Hey Leo Echo inside the window cedes to the first; the
        # personal phrase's own contest is untouched by either.
        late_leo = M.arbiter("").claim("office", 0.7)
        return leo, mermaid, late_leo
    assert asyncio.run(go()) == ("kitchen", "girls_room", "kitchen")


def test_one_phrase_heard_by_two_echoes_is_one_contest():
    async def go():
        first = M.arbiter("hey wing nut").claim("girls_room", 0.7)
        second = M.arbiter("hey wing nut").claim("hall", 0.7)
        return first, second
    assert asyncio.run(go()) == ("girls_room", "girls_room")


def test_release_drops_a_claim_in_every_arbiter():
    async def go():
        M.arbiter("").claim("kitchen", 0.7)
        M.arbiter("hey grok").claim("kitchen", 0.7)
        M.release("kitchen")
        return (M.arbiter("").claim("office", 0.7),
                M.arbiter("hey grok").claim("office", 0.7))
    assert asyncio.run(go()) == ("office", "office")


# ── Install before switch ────────────────────────────────────────────────────

def test_an_empty_list_is_pushed_as_it_is():
    cfg = {"owwModel": "hey_leo_v6", "owwExtraModels": []}
    out, held = M.hold_extras("kitchen", cfg)
    assert out == cfg and held == []
    assert M.pushed("kitchen") == []


def test_a_partial_push_is_left_alone():
    out, held = M.hold_extras("kitchen", {"ledScene": "pride"})
    assert out == {"ledScene": "pride"} and held == []
    assert "kitchen" not in M._pushed


def test_an_extra_is_listed_only_once_known_present():
    cfg = {"owwExtraModels": [MERMAID, GROK]}
    out, held = M.hold_extras("kitchen", cfg)
    assert out["owwExtraModels"] == [] and held == ["hey_princess_mermaid", "hey_grok"]
    assert cfg["owwExtraModels"] == [MERMAID, GROK], "the caller's dict is not changed"
    M.note_present("kitchen", ["hey_princess_mermaid"])
    out, held = M.hold_extras("kitchen", cfg)
    assert out["owwExtraModels"] == [MERMAID] and held == ["hey_grok"]
    assert M.pushed("kitchen") == [MERMAID]
    assert M.would_change("kitchen", cfg) is False
    M.note_present("kitchen", ["hey_grok"])
    assert M.would_change("kitchen", cfg) is True
    out, held = M.hold_extras("kitchen", cfg)
    assert out["owwExtraModels"] == [MERMAID, GROK] and held == []


def test_an_inventory_replaces_what_is_known_by_md5():
    def asset(name, md5):
        return em_oww_assets.Asset(name, None, md5, 1, "classifier")
    desired = [asset("hey_leo_v6.onnx", "a"), asset("hey_princess_mermaid.onnx", "b"),
               asset("hey_grok.onnx", "c"),
               em_oww_assets.Asset("melspectrogram.onnx", None, "d", 1, "shared")]
    M.note_inventory("kitchen", desired, {
        "hey_leo_v6.onnx": ("a", 1), "hey_princess_mermaid.onnx": ("b", 2),
        "hey_grok.onnx": ("stale", 3), "melspectrogram.onnx": ("d", 4)})
    assert M._ready["kitchen"] == {"hey_leo_v6", "hey_princess_mermaid"}


class _Live:
    oww_shadow_capable = True
    mic_capable = True
    capabilities = ["oww_shadow", "oww_trigger", "oww_extras", "mic"]


def test_prepare_push_starts_one_install_per_held_set(monkeypatch):
    started = []
    import em_oww_sync

    async def install(device_id, held):
        started.append((device_id, held))
    monkeypatch.setattr(em_oww_sync, "install_extras_then_push", install)

    async def go():
        cfg = {"owwExtraModels": [MERMAID]}
        M.prepare_push("kitchen", _Live(), cfg)
        M.prepare_push("kitchen", _Live(), cfg)         # same held set: no second
        M.prepare_push("kitchen", _Live(), cfg, catch_up=False)
        old = _Live()
        old.oww_shadow_capable = False
        M.prepare_push("office", old, cfg)              # cannot score: no install
        before = _Live()
        before.capabilities = ["oww_shadow", "oww_trigger", "mic"]
        M.prepare_push("porch", before, cfg)            # no oww_extras: no install
        M.prepare_push("hall", None, cfg)
        await asyncio.sleep(0)
    asyncio.run(go())
    assert started == [("kitchen", ["hey_princess_mermaid"])]


def test_prepare_push_with_nothing_held_starts_nothing(monkeypatch):
    import em_oww_sync

    async def install(device_id, held):
        raise AssertionError("nothing is held")
    monkeypatch.setattr(em_oww_sync, "install_extras_then_push", install)
    cfg = {"owwModel": "hey_leo_v6", "owwExtraModels": []}
    assert M.prepare_push("kitchen", _Live(), cfg) == cfg


def test_extras_are_negotiated_by_capability():
    import re
    from pathlib import Path
    go = (Path(__file__).resolve().parents[2] / "device/internal/client/control.go").read_text()
    body = re.search(r'func capabilities\(\) \[\]string \{(.*?)\n\}', go, re.S).group(1)
    assert '"oww_extras"' in body, "firmware must announce the capability the controller gates on"
    assert M.extras_capable(_Live())
    assert not M.extras_capable(object())
