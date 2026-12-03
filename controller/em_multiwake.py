"""
More than one wake phrase per Echo: personal wake words (HV-63).

An Echo scores its primary wake word (`owwModel`, the house's "Hey Leo") and,
on the same embedding stream, the classifiers in `owwExtraModels`:
``[{"model": "hey_princess_mermaid", "threshold": 0.65, "personal": true}]``.
A crossing names the classifier that won (`oww_wake` `model`); absent, it was
the primary, which is all older firmware can send. With the list empty (the
default) nothing here changes what the controller does.

A PERSONAL phrase belongs to one person. Its wake is accepted only when the
wake check (`em_wakeverify`) says that person said it, and every failure of
that check rejects, silently: no listen_ack, no wake sound, no ring, no turn.
The Echo draws no ring for it at the crossing; the ring comes from the turn,
after the check. It never barges in over a reply.

This module holds what the rest of the controller asks about a wake:

- the phrase catalogue (add-on option ``personal_wake_words``, env
  ``PERSONAL_WAKE_WORDS``): JSON, the shape home-voice-hub owns in
  ``config/personal-wake.json``. Read for the phrase a model stands for (sent
  to the checker and to Home Assistant as ``wake_word_phrase``) and whether it
  is enabled. Empty by default.
- `classify`: what one wake was (primary, personal, which phrase), from what
  this controller last pushed to that Echo.
- one arbiter per phrase. A contest is only ever among wakes of the same
  phrase, compared by score relative to each Echo's threshold, so a Hey Leo in
  one room never cancels a personal phrase in another.
- install-before-switch for the extras: a config lists an extra only once the
  Echo is known to hold its classifier at the controller's md5 (`hold_extras`;
  em_oww_sync fills in what is known).
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

import em_arbiter
import em_config_types
import em_oww_models
import em_state
import em_wakeverify

log = logging.getLogger("echomuse.multiwake")

KEY = "owwExtraModels"
ENV_CATALOGUE = "PERSONAL_WAKE_WORDS"
# The firmware scores at most this many extras (shadow.MaxExtras): Hey Leo
# plus three personal phrases plus one slot.
MAX_EXTRAS = em_config_types.MAX_EXTRA_MODELS


# ── The catalogue ────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Phrase:
    """One catalogue entry the controller can use (model named, phrase set)."""
    id: str
    phrase: str        # lowercase, as said
    model: str         # classifier stem
    enabled: bool = True
    person: str | None = None


def parse_catalogue(raw) -> list[Phrase]:
    """The catalogue from the option's JSON text (or an already-parsed list).

    Tolerant by entry: an entry with no model or no phrase (Lucas's slot) is
    a placeholder and is skipped, and a malformed one is skipped with a
    warning. Unreadable JSON is an empty catalogue, never an exception: the
    catalogue only names phrases, and a typo in it must not stop the
    controller. Personal wakes still need the checker, which fails closed.
    """
    if raw is None or raw == "":
        return []
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError:
            log.warning(f"{ENV_CATALOGUE} is not JSON — no personal phrases named")
            return []
    if not isinstance(data, list):
        log.warning(f"{ENV_CATALOGUE} is not a JSON list — no personal phrases named")
        return []
    out: list[Phrase] = []
    for item in data:
        if not isinstance(item, Mapping):
            continue
        model, phrase = item.get("model"), item.get("phrase")
        if not isinstance(model, str) or not model.strip():
            continue
        if not isinstance(phrase, str) or not phrase.strip():
            continue
        person = item.get("person")
        out.append(Phrase(
            id=str(item.get("id") or ""),
            phrase=" ".join(phrase.lower().split()),
            model=em_oww_models.prediction_key(model.strip()),
            enabled=item.get("enabled", True) is not False,
            person=person if isinstance(person, str) and person else None,
        ))
    return out


_catalogue: list[Phrase] | None = None


def catalogue() -> list[Phrase]:
    """Process catalogue, read once. Tests set ``_catalogue`` around this."""
    global _catalogue
    if _catalogue is None:
        _catalogue = parse_catalogue(os.environ.get(ENV_CATALOGUE, ""))
        if _catalogue:
            log.info("personal wake phrases: %s", ", ".join(
                f"{p.phrase!r}={p.model}{'' if p.enabled else ' (disabled)'}"
                for p in _catalogue))
    return _catalogue


def entry_for(stem: str) -> Phrase | None:
    for p in catalogue():
        if p.model == stem:
            return p
    return None


# ── owwExtraModels ───────────────────────────────────────────────────────────

def list_fits(value) -> bool:
    return em_config_types.fits(em_config_types.EXTRA_MODELS, value)


def extras_of(config: Mapping | None) -> list[dict]:
    """The config's extras, normalised; [] for none, or for a bad value."""
    value = (config or {}).get(KEY)
    if not list_fits(value):
        return []
    return [{"model": x["model"].strip(), "threshold": float(x["threshold"]),
             "personal": x["personal"]} for x in value]


def stems(extras: Iterable[Mapping]) -> list[str]:
    return [em_oww_models.prediction_key(x["model"]) for x in extras]


# ── What one wake was ────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Wake:
    model: str          # the classifier stem that fired
    primary: bool
    personal: bool
    phrase: str         # lowercase phrase, "" when none is known
    threshold: float | None
    # False: not something this controller told the Echo to listen for, or
    # its catalogue entry is disabled. Such a wake is closed, never served.
    allowed: bool = True

    @property
    def arb_key(self) -> str:
        """Which arbiter contests this wake: "" is the primary's."""
        return "" if self.primary else (self.phrase or self.model)


PRIMARY_UNKNOWN = Wake(model="", primary=True, personal=False, phrase="", threshold=None)

# device_id -> the owwExtraModels list last pushed to it (after hold_extras).
_pushed: dict[str, list[dict]] = {}


def pushed(device_id: str) -> list[dict]:
    return list(_pushed.get(device_id, []))


def classify(device_id: str, primary_model: str, model) -> Wake:
    """What a wake from this Echo was, from what it was last pushed.

    No model (older firmware), or the primary's stem: the primary. A model
    pushed as an extra: that extra. Anything else is a wake the Echo was not
    told to listen for (a push still in flight, a controller restart since):
    not allowed, which closes it — a personal phrase must never be served on
    a guess.
    """
    primary_stem = em_oww_models.prediction_key(primary_model or "")
    stem = model.strip() if isinstance(model, str) else ""
    if not stem or stem == primary_stem:
        return Wake(model=primary_stem, primary=True, personal=False,
                    phrase="", threshold=None)
    entry = entry_for(stem)
    for x in _pushed.get(device_id, []):
        if em_oww_models.prediction_key(x["model"]) == stem:
            personal = bool(x["personal"]) or entry is not None
            return Wake(model=stem, primary=False, personal=personal,
                        phrase=entry.phrase if entry else "",
                        threshold=x["threshold"],
                        allowed=entry is None or entry.enabled)
    return Wake(model=stem, primary=False, personal=True,
                phrase=entry.phrase if entry else "", threshold=None,
                allowed=False)


def classify_event(device, ev: Mapping) -> Wake:
    return classify(getattr(device, "device_id", "") or "",
                    getattr(device, "oww_model", "") or "", ev.get("model"))


def is_extra(device, ev: Mapping) -> bool:
    """A wake from an extra classifier. Extras never barge in (the Echo
    drops them over a reply; this catches one during the thinking phase)."""
    return not classify_event(device, ev).primary


def arb_score(wake: Wake, score, threshold) -> float | None:
    """The score a contest compares: the primary's as it always was, an
    extra's relative to its own bar (score / threshold)."""
    if score is None:
        return None
    if wake.primary:
        return float(score)
    bar = threshold if threshold else wake.threshold
    if not bar:
        return float(score)
    return float(score) / float(bar)


def wake_record(wake: Wake, score, threshold, noise_floor) -> dict:
    """`device.last_wake` for this wake. The model is the one that FIRED,
    from the event, never the device's configured primary."""
    rec = {
        "model":       wake.model,
        "score":       round(float(score), 4),
        "threshold":   round(float(threshold), 4),
        "noise_floor": round(float(noise_floor or 0.0), 5),
    }
    if not wake.primary:
        rec["phrase"] = wake.phrase
        rec["personal"] = wake.personal
    return rec


def ha_phrase(wake_info, advertised: str) -> str:
    """`wake_word_phrase` for Home Assistant: the phrase that fired.

    The primary keeps the advertised name (em_oww_models.display_name), which
    is what HA's wake word select compares against. A personal phrase is not
    advertised, so HA uses the satellite's first pipeline for it, the same
    one Hey Leo uses; what the phrase is FOR is home-voice-hub's to read.
    """
    phrase = (wake_info or {}).get("phrase") if isinstance(wake_info, Mapping) else None
    return phrase if isinstance(phrase, str) and phrase else advertised


# ── One arbiter per phrase ───────────────────────────────────────────────────

_arbiters: dict[str, em_arbiter.WakeArbiter] = {}


def arbiter(key: str = "") -> em_arbiter.WakeArbiter:
    """The primary's arbiter for "", else this phrase's own."""
    if not key:
        return em_state.wake_arbiter
    arb = _arbiters.get(key)
    if arb is None:
        arb = _arbiters[key] = em_arbiter.WakeArbiter()
    return arb


def release(device_id: str) -> None:
    """Drop every claim this device holds, whatever the phrase."""
    em_state.wake_arbiter.release(device_id)
    for arb in _arbiters.values():
        arb.release(device_id)


# ── Install before switch ────────────────────────────────────────────────────

# device_id -> classifier stems known present on it at the controller's md5,
# learned this process from an inventory or a verified install. Unknown is
# not present: an extra is listed only once it is known to be there.
_ready: dict[str, set[str]] = {}


def note_present(device_id: str, present: Iterable[str]) -> None:
    _ready.setdefault(device_id, set()).update(present)


def note_inventory(device_id: str, desired, installed: Mapping) -> None:
    """Replace what is known from one successful listing: every desired
    classifier the Echo holds at the controller's md5."""
    have = set()
    for a in desired:
        if getattr(a, "kind", "") != "classifier":
            continue
        got = installed.get(a.name)
        if got is not None and got[0] == a.md5:
            have.add(a.name[: -len(".onnx")])
    _ready[device_id] = have


def forget(device_id: str) -> None:
    _ready.pop(device_id, None)
    _pushed.pop(device_id, None)


def hold_extras(device_id: str, config: dict) -> tuple[dict, list[str]]:
    """`config` with owwExtraModels cut to the extras the Echo is known to
    hold, and the stems held back.

    Every model a pushed config lists is on the Echo at the controller's md5:
    the extras' install-before-switch, entry by entry, so one phrase still
    installing does not hold back another that is ready. The primary is
    em_oww_sync.hold_back_model's. A config without the key is returned
    as it is (a partial push), and records nothing.
    """
    if KEY not in config:
        return config, []
    extras = extras_of(config)
    ready = _ready.get(device_id, set())
    sent, held = [], []
    for x in extras:
        stem = em_oww_models.prediction_key(x["model"])
        (sent if stem in ready else held).append(x if stem in ready else stem)
    _pushed[device_id] = sent
    if held:
        log.info(f"[{device_id}] extra wake word(s) held until installed: {', '.join(held)}")
    return {**config, KEY: sent}, held


def would_change(device_id: str, config: Mapping) -> bool:
    """Whether pushing `config` now would list different extras than the
    Echo was last sent: an extra has become ready since."""
    if KEY not in config:
        return False
    ready = _ready.get(device_id, set())
    now = [x for x in extras_of(config)
           if em_oww_models.prediction_key(x["model"]) in ready]
    return now != _pushed.get(device_id, [])


# device_id -> the held set a catch-up install was last started for, so a
# model the controller cannot supply is tried once per change, not per push.
_attempted: dict[str, frozenset] = {}


def extras_capable(live) -> bool:
    """Firmware that scores owwExtraModels announces `oww_extras`. Older
    firmware ignores the key; nothing is installed for it."""
    return "oww_extras" in (getattr(live, "capabilities", None) or [])


def prepare_push(device_id: str, live, config: dict, *, catch_up: bool = True) -> dict:
    """Every full config push to an Echo goes through here (after the type
    filter): extras it is not known to hold are left off the list, and an
    install is started for them; the config that lists them follows the
    install (em_oww_sync.install_extras_then_push)."""
    config, held = hold_extras(device_id, config)
    if not held or not catch_up or live is None:
        return config
    if not (getattr(live, "oww_shadow_capable", False) and getattr(live, "mic_capable", False)
            and extras_capable(live)):
        return config
    key = frozenset(held)
    if _attempted.get(device_id) == key:
        return config
    _attempted[device_id] = key
    import em_oww_sync  # em_oww_sync imports this module
    import em_tasks
    try:
        em_tasks.spawn(em_oww_sync.install_extras_then_push(device_id, sorted(held)),
                       name=f"extras-{device_id}")
    except RuntimeError:
        _attempted.pop(device_id, None)  # no loop (a test calling it bare)
    return config


# ── Closing a wake that must not be served ───────────────────────────────────

async def closed_unless_allowed(device, session, wake: Wake) -> bool:
    """Close a wake from a classifier this Echo was not told to listen for,
    or whose catalogue entry is disabled. True when it was closed."""
    if wake.allowed:
        return False
    await device.listen_close(session, "unknown_model")
    log.info(f"[{device.device_id}] wake from {wake.model!r} closed — not a phrase in use")
    return True


async def closed_unless_vouched(device, session, wake: Wake, verify) -> bool:
    """Before a stand-down that shows a cue (no Home Assistant): a personal
    phrase waits for its check, and one nobody vouched for is closed with
    nothing shown. True when it was closed. The house word is untouched."""
    if not wake.personal or await em_wakeverify.finish(verify):
        return False
    await device.listen_close(session, "rejected")
    log.info(f"[{device.device_id}] personal wake rejected (no HA either) — silent")
    return True
