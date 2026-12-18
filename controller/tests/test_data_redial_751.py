"""
A redialled /data closes the one it replaces (upstream wilbowes/EchoMuse#751,
ported in HV-260).

An Echo that loses power or WiFi mid-stream redials /data before the
controller has noticed the old connection is dead. handle_data used to just
overwrite device.data_ws, leaving the old socket open until WS_PING_TIMEOUT_S
(30 s). It now closes the replaced socket (1000, "replaced") as a task; the
old handler's finally already leaves data_ws alone when it is not its own, so
playback carries on over the new connection.

Driven through the real handle_data with fake sockets; only the link-auth and
follows-control checks and the BLE slot sync are stubbed.
"""

import asyncio
import json

import pytest

import _oww_stub

_oww_stub.install()

import em_controller  # noqa: E402 — must follow the stub
import em_state  # noqa: E402

DEVICE_ID = "G090LF0000000751"


@pytest.fixture(autouse=True, scope="module")
def _drop_the_stub():
    yield
    _oww_stub.uninstall()


class FakeWS:
    """A /data socket: identifies, then carries no frames until closed."""

    def __init__(self, port: int):
        self.remote_address = ("192.0.2.10", port)
        self.closes: list[tuple] = []
        self._closed = asyncio.Event()

    async def recv(self):
        return json.dumps({"type": "identify", "device_id": DEVICE_ID})

    async def close(self, code: int = 1000, reason: str = ""):
        self.closes.append((code, reason))
        self._closed.set()

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self._closed.wait()
        raise StopAsyncIteration


@pytest.fixture
def wired(monkeypatch):
    async def auth_ok(*_a, **_k):
        return True

    async def no_slots(*_a, **_k):
        return None

    monkeypatch.setattr(em_controller, "_link_auth_ok", auth_ok)
    monkeypatch.setattr(em_controller, "_not_from_control", lambda *_a: None)
    monkeypatch.setattr(em_controller.em_ble_proxy, "sync_slots", no_slots)
    monkeypatch.setattr(em_state, "devices", {})


async def _until(cond, what: str, timeout: float = 2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.01)


def test_a_redialled_data_connection_closes_the_old_one(wired):
    async def main():
        device = em_controller.Device(DEVICE_ID, "192.0.2.10", ["mic", "speaker"], None)
        em_state.devices[DEVICE_ID] = device
        old, new = FakeWS(40001), FakeWS(40002)

        first = asyncio.create_task(em_controller.handle_data(old))
        await _until(lambda: device.data_ws is old, "the first /data to attach")
        assert old.closes == []

        second = asyncio.create_task(em_controller.handle_data(new))
        await _until(lambda: device.data_ws is new, "the redial to attach")
        await _until(lambda: old.closes, "the replaced socket to be closed")
        assert old.closes == [(1000, "replaced")], old.closes

        # The old handler unwinds without touching the new connection.
        await asyncio.wait_for(first, 2)
        assert device.data_ws is new, "the old handler's finally took the new socket"
        assert device.data_ready.is_set()
        assert new.closes == [], "the new connection must stay open"

        await new.close()
        await asyncio.wait_for(second, 2)
        assert device.data_ws is None
        return True

    assert asyncio.run(main())


def test_a_first_connection_closes_nothing(wired):
    async def main():
        device = em_controller.Device(DEVICE_ID, "192.0.2.10", ["mic"], None)
        em_state.devices[DEVICE_ID] = device
        only = FakeWS(40003)
        task = asyncio.create_task(em_controller.handle_data(only))
        await _until(lambda: device.data_ws is only, "the /data to attach")
        await asyncio.sleep(0.05)
        assert only.closes == []
        await only.close()
        await asyncio.wait_for(task, 2)
        return True

    assert asyncio.run(main())
