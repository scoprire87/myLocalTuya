"""Regression tests for problems that froze Home Assistant or broke the login."""

import asyncio
import threading
from unittest.mock import MagicMock, patch

from homeassistant.core import HomeAssistant

from custom_components.mylocaltuya.cloud import CloudAuthError, TuyaCloud
from custom_components.mylocaltuya.const import DOMAIN
from custom_components.mylocaltuya.device import TuyaLocalDevice

from .fixtures import PLUG_SPEC, PLUG_STATUS, device_conf
from .test_init import _entry, _wait


async def test_wake_pipe_never_blocks_event_loop(hass: HomeAssistant) -> None:
    """An offline device keeps broadcasting: poking it must never block.

    The worker thread only drains the wake pipe while connected. Before the
    fix every UDP broadcast wrote one byte; after ~280 bytes send() blocked
    the event loop forever and Home Assistant froze.
    """
    discovery = MagicMock()
    device = TuyaLocalDevice(
        hass,
        device_conf("plug1", "Presa", "cz", PLUG_SPEC, PLUG_STATUS),
        discovery,
        lambda *a: None,
        lambda *a: None,
    )
    done = threading.Event()

    def poke_a_lot() -> None:
        for _ in range(20000):
            device._poke()  # noqa: SLF001
        done.set()

    thread = threading.Thread(target=poke_a_lot, daemon=True)
    thread.start()
    assert done.wait(5), "_poke() blocked"

    # Draining re-arms the pipe: the next poke writes again
    device._drain_wake()  # noqa: SLF001
    assert not device._wake_pending.is_set()  # noqa: SLF001
    device._poke()  # noqa: SLF001
    assert device._wake_r.recv(16) == b"x"  # noqa: SLF001

    device._wake_r.close()  # noqa: SLF001
    device._wake_w.close()  # noqa: SLF001


async def test_expired_login_stops_cloud_and_asks_reauth(
    hass: HomeAssistant, fake_tuya
) -> None:
    """Token expired: one reauth request, no more cloud calls."""
    fake_tuya.state = {
        "plug1": {"1": True},
        "bulb1": {"20": True},
        "ac1": {"1": True},
    }
    calls = {"n": 0}

    def _expired(self, *args):
        calls["n"] += 1
        raise CloudAuthError("network error:(1010) token is expired")

    with (
        patch.object(TuyaCloud, "list_device_ids", _expired),
        patch.object(TuyaCloud, "fetch_devices", _expired),
    ):
        entry = _entry()
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await _wait(hass, lambda: entry.runtime_data.cloud_auth_failed)

        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        assert [f["context"]["source"] for f in flows] == ["reauth"]
        assert calls["n"] == 1

        # Local key rejected afterwards: the cloud is not contacted again
        from custom_components.mylocaltuya import async_refresh_from_cloud

        assert await async_refresh_from_cloud(hass, entry, {"plug1"}) == []
        assert calls["n"] == 1
        assert len(hass.config_entries.flow.async_progress_by_handler(DOMAIN)) == 1

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_refreshed_token_is_stored(hass: HomeAssistant, fake_tuya) -> None:
    """Tuya rotates the refresh token: the new one must be saved at once."""
    fake_tuya.state = {"plug1": {"1": True}, "bulb1": {"20": True}, "ac1": {"1": True}}
    new_token = {
        "t": 1700000000000,
        "expire_time": 7200,
        "uid": "uid",
        "access_token": "new-access",
        "refresh_token": "new-refresh",
    }

    def _list_ok(self):
        # what the SDK does after refreshing the access token
        self._manager.customer_api.token_listener.update_token(new_token)
        self._manager.customer_api.token_info.access_token = "new-access"
        self._manager.customer_api.token_info.refresh_token = "new-refresh"
        self._manager.customer_api.token_info.expire_time = 1700007200000
        return {"plug1", "bulb1", "ac1"}

    with patch.object(TuyaCloud, "list_device_ids", _list_ok):
        entry = _entry()
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await _wait(
            hass, lambda: entry.data["token_info"].get("refresh_token") == "new-refresh"
        )
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_cloud_calls_are_serialized(hass: HomeAssistant, fake_tuya) -> None:
    """Parallel refreshes would invalidate each other's refresh token."""
    fake_tuya.state = {"plug1": {"1": True}, "bulb1": {"20": True}, "ac1": {"1": True}}
    active = {"now": 0, "max": 0}
    lock = threading.Lock()

    def _fetch(self, only=None):
        with lock:
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
        threading.Event().wait(0.1)
        with lock:
            active["now"] -= 1
        return []

    with patch.object(TuyaCloud, "fetch_devices", _fetch):
        entry = _entry()
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        from custom_components.mylocaltuya import async_refresh_from_cloud

        await asyncio.gather(
            *(async_refresh_from_cloud(hass, entry, {d}) for d in ("plug1", "bulb1", "ac1"))
        )
    assert active["max"] == 1
    assert await hass.config_entries.async_unload(entry.entry_id)


async def _setup_with_rejected_key(hass, fake_tuya, fetch):
    """Plug whose local key is rejected (wrong protocol for every version)."""
    from homeassistant.helpers import issue_registry as ir

    fake_tuya.state = {"plug1": {"1": True}, "bulb1": {"20": True}, "ac1": {"1": True}}
    fake_tuya.accepted_version = 9.9  # every attempt -> "914 check key"
    entry = _entry()
    entry.add_to_hass(hass)
    with (
        patch.object(TuyaCloud, "fetch_devices", fetch),
        patch("custom_components.mylocaltuya.device.FAILURES_BEFORE_CLOUD_REFRESH", 1),
        patch("custom_components.mylocaltuya.device.RECONNECT_MIN_DELAY", 0.01),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        issue_id = f"local_key_{entry.entry_id}_plug1"
        await _wait(
            hass, lambda: ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
        )
    return entry, ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


async def test_issue_when_login_expired(hass: HomeAssistant, fake_tuya) -> None:
    def _expired(self, only=None):
        raise CloudAuthError("network error:(1010) token is expired")

    entry, issue = await _setup_with_rejected_key(hass, fake_tuya, _expired)
    assert issue.translation_key == "local_key_login"
    assert issue.translation_placeholders == {"name": "Presa"}
    await hass.config_entries.async_unload(entry.entry_id)


async def test_issue_when_cloud_has_same_key(hass: HomeAssistant, fake_tuya) -> None:
    def _same(self, only=None):
        return [dict(_entry().data["devices"]["plug1"])]

    entry, issue = await _setup_with_rejected_key(hass, fake_tuya, _same)
    assert issue.translation_key == "local_key_unchanged"

    # The device accepts the key again -> the warning goes away
    from homeassistant.helpers import issue_registry as ir

    fake_tuya.accepted_version = None
    entry.runtime_data.devices["plug1"]._poke()  # noqa: SLF001
    await _wait(
        hass,
        lambda: ir.async_get(hass).async_get_issue(
            DOMAIN, f"local_key_{entry.entry_id}_plug1"
        )
        is None,
    )
    await hass.config_entries.async_unload(entry.entry_id)
