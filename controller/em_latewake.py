"""
em_latewake.py — stop the turn of a Dot that a clearly louder one outranks
===========================================================================

HV-495. The copies of one "Hey Leo" can reach the controller more than a
second apart, and the far Dot's can be first. em_arbiter decides which Dot is
nearer; when that changes after the far Dot was told it won, `revoke` stops
its turn so it neither answers nor holds the hub's turn.

It reads where the turn really is, never the arbiter's own flags: a button
turn or another phrase can set those.

- Not started yet (the wake check, the cooldown wait): the Dot is marked, and
  its turn stands down at the next of `em_arbiter.take_ceded`'s checks.
- Running, no reply yet: cancelled, and Home Assistant's pipeline aborted,
  exactly as a wake word over a thinking Dot does.
- The reply has begun: left alone. Cutting a Leo off mid-answer is worse than
  two Dots answering, and by then the request has been acted on.
"""

from __future__ import annotations

import logging

import em_esphome as esphome
import em_state

log = logging.getLogger("echomuse")

OUTCOME = "ceded"


def reply_begun(satellite, device) -> bool:
    """Home Assistant has decided the reply, or the Dot is speaking it."""
    return bool(satellite._intent_ended or satellite._tts_started
                or satellite._tts_audio_url or device.speaking)


def revoke(device_id: str, to: str) -> str:
    """Stop `device_id`'s won wake in favour of `to`.

    "pending" (had not started), "pipeline" (running, aborted), or "" when
    the turn must be left alone.
    """
    device = em_state.devices.get(device_id)
    if device is None:
        return "pending"  # disconnected: there is no turn left to stop
    server = esphome.get_server(device_id)
    satellite = server.get_satellite() if server is not None else None
    if satellite is None or not satellite._turn_active:
        device.wake_ceded_to = to
        return "pending"
    trace = satellite._trace
    if (trace is None or not trace.trigger.startswith("wakeword")
            or reply_begun(satellite, device)):
        return ""
    log.info(f"[{device_id}] Turn ceded to {to} — it heard the same wake word "
             f"clearly louder")
    device.cancel_event.set()
    satellite.cancel_turn(abort_ha=True, reason=OUTCOME)
    return "pipeline"
