"""myLocalTuya: local control of Tuya devices, configured with a QR code."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, issue_registry as ir

from .cloud import CloudAuthError, CloudError, TuyaCloud
from .const import (
    CLOUD_ERROR_BACKOFF,
    CLOUD_REFRESH_MIN_INTERVAL,
    CONF_DEVICES,
    CONF_ENDPOINT,
    CONF_TERMINAL_ID,
    CONF_TOKEN_INFO,
    CONF_USER_CODE,
    DEV_HOST,
    DEV_LOCAL_KEY,
    DEV_MANUAL_HOST,
    DEV_NODE_ID,
    DEV_PARENT,
    DEV_PRODUCT_NAME,
    DEV_SUB,
    DEV_VERSION,
    DOMAIN,
    PLATFORMS,
)
from .device import TuyaBaseDevice, TuyaLocalDevice, TuyaSubDevice
from .discovery import TuyaDiscovery, async_get_discovery, async_release_discovery
from .mapping import Plan, plan_entities

_LOGGER = logging.getLogger(__name__)

# Keys that belong to the local setup and must survive a cloud refresh
LOCAL_KEYS = (DEV_HOST, DEV_VERSION, DEV_MANUAL_HOST)
# Keys kept from the old config when the cloud does not provide them
STICKY_KEYS = (DEV_PARENT, DEV_NODE_ID)


def merge_device(new: dict, old: dict) -> dict:
    """Merge freshly downloaded data with what we learned locally."""
    merged = {**new, **{k: old[k] for k in LOCAL_KEYS if k in old}}
    for key in STICKY_KEYS:
        if not merged.get(key) and old.get(key):
            merged[key] = old[key]
    return merged


@dataclass
class RuntimeData:
    """Objects living while the entry is loaded."""

    discovery: TuyaDiscovery
    devices: dict[str, TuyaBaseDevice] = field(default_factory=dict)
    plans: dict[TuyaBaseDevice, list[Plan]] = field(default_factory=dict)
    last_refresh: dict[str, float] = field(default_factory=dict)
    # One cloud call at a time: every call may rotate the refresh token,
    # parallel calls with the same old token would invalidate each other.
    cloud_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Set when the Tuya login expired: no more cloud calls until a new login
    cloud_auth_failed: bool = False
    # After a cloud error, wait before trying again
    cloud_paused_until: float = 0.0


type MyLocalTuyaConfigEntry = ConfigEntry[RuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: MyLocalTuyaConfigEntry) -> bool:
    """Set up from a config entry."""
    discovery = await async_get_discovery(hass)
    runtime = RuntimeData(discovery=discovery)
    entry.runtime_data = runtime

    @callback
    def network_changed(dev_id: str, host: str, version: str) -> None:
        devices = dict(entry.data[CONF_DEVICES])
        conf = devices.get(dev_id)
        if conf is None:
            return
        new = dict(conf)
        if not conf.get(DEV_MANUAL_HOST):
            new[DEV_HOST] = host
        if version:
            new[DEV_VERSION] = version
        if new == conf:
            return
        _LOGGER.info("%s: now at %s (v%s)", conf.get("name"), host, version)
        devices[dev_id] = new
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_DEVICES: devices}
        )
        if (device := runtime.devices.get(dev_id)) is not None:
            device.async_update_config(new)

    @callback
    def need_refresh(dev_id: str) -> None:
        if runtime.cloud_auth_failed:
            async_key_issue(hass, entry, dev_id, KEY_ISSUE_LOGIN)
            return
        now = time.monotonic()
        last = runtime.last_refresh.get(dev_id)
        if last is not None and now - last < CLOUD_REFRESH_MIN_INTERVAL:
            return
        runtime.last_refresh[dev_id] = now
        _LOGGER.info(
            "%s: local key rejected, fetching a new one from the cloud", dev_id
        )
        entry.async_create_background_task(
            hass, async_refresh_key(hass, entry, dev_id), "mylocaltuya_refresh"
        )

    @callback
    def node_id_detected(dev_id: str, node_id: str) -> None:
        devices = dict(entry.data[CONF_DEVICES])
        if dev_id not in devices:
            return
        devices[dev_id] = {**devices[dev_id], DEV_NODE_ID: node_id}
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_DEVICES: devices}
        )
        if isinstance(device := runtime.devices.get(dev_id), TuyaSubDevice):
            device.async_update_config(devices[dev_id])

    confs = entry.data[CONF_DEVICES]
    # Directly connected devices (and gateways) first, then sub-devices
    for dev_id, conf in sorted(confs.items(), key=lambda kv: bool(kv[1].get(DEV_SUB))):
        device: TuyaBaseDevice
        if conf.get(DEV_SUB):
            device = TuyaSubDevice(hass, conf)
            gateway = runtime.devices.get(conf.get(DEV_PARENT) or "")
            if isinstance(gateway, TuyaLocalDevice):
                gateway.async_add_child(device)
        else:
            device = TuyaLocalDevice(
                hass, conf, discovery, network_changed, need_refresh, node_id_detected
            )
        runtime.devices[dev_id] = device
        runtime.plans[device] = plan_entities(conf.get("category", ""), device.spec)

    # Register devices up front: hubs without entities must exist for via_device
    # (gateways come first in runtime.devices, so a parent is always known
    # before its children)
    registry = dr.async_get(hass)
    registry_ids: dict[str, str] = {}
    for device in runtime.devices.values():
        parent = device.conf.get(DEV_PARENT) if device.conf.get(DEV_SUB) else None
        dev_entry = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, device.id)},
            name=device.name,
            manufacturer="Tuya",
            model=device.conf.get(DEV_PRODUCT_NAME) or None,
        )
        registry_ids[device.id] = dev_entry.id
        via = registry_ids.get(parent or "")
        if dev_entry.via_device_id != via:
            registry.async_update_device(dev_entry.id, via_device_id=via)

    # Drop registry devices that are no longer configured
    for dev_entry in dr.async_entries_for_config_entry(registry, entry.entry_id):
        ids = {i for domain, i in dev_entry.identifiers if domain == DOMAIN}
        if not ids & runtime.devices.keys():
            registry.async_update_device(
                dev_entry.id, remove_config_entry_id=entry.entry_id
            )

    # Warnings about rejected local keys disappear once the device is back,
    # and those of devices no longer configured are dropped.
    issues = ir.async_get(hass)
    prefix = f"local_key_{entry.entry_id}_"
    for domain, issue_id in list(issues.issues):
        if (
            domain == DOMAIN
            and issue_id.startswith(prefix)
            and issue_id[len(prefix) :] not in runtime.devices
        ):
            ir.async_delete_issue(hass, DOMAIN, issue_id)
    for device in runtime.devices.values():
        if isinstance(device, TuyaLocalDevice):
            entry.async_on_unload(
                device.async_add_listener(_clear_issue_when_available(hass, entry, device))
            )

    for device in runtime.devices.values():
        if isinstance(device, TuyaLocalDevice):
            device.async_start()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Devices removed from the Smart Life app disappear here too
    entry.async_create_background_task(
        hass, async_remove_deleted_devices(hass, entry), "mylocaltuya_sync"
    )
    return True


KEY_ISSUE_LOGIN = "login"  # key rejected, Tuya login expired
KEY_ISSUE_CLOUD = "cloud"  # key rejected, cloud unreachable
KEY_ISSUE_UNCHANGED = "unchanged"  # key rejected, the cloud has no newer key


def _key_issue_id(entry: ConfigEntry, dev_id: str) -> str:
    return f"local_key_{entry.entry_id}_{dev_id}"


@callback
def async_key_issue(
    hass: HomeAssistant, entry: ConfigEntry, dev_id: str, reason: str
) -> None:
    """Warn (in Settings > Repairs) that a device rejects its local key."""
    issue_id = _key_issue_id(entry, dev_id)
    name = entry.data[CONF_DEVICES].get(dev_id, {}).get("name") or dev_id
    existing = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    if existing is not None and existing.translation_key == f"local_key_{reason}":
        return
    _LOGGER.warning("%s: local key rejected (%s)", name, reason)
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=f"local_key_{reason}",
        translation_placeholders={"name": name},
    )


def _clear_issue_when_available(
    hass: HomeAssistant, entry: ConfigEntry, device: TuyaBaseDevice
):
    issue_id = _key_issue_id(entry, device.id)

    @callback
    def _check() -> None:
        if device.available and ir.async_get(hass).async_get_issue(DOMAIN, issue_id):
            ir.async_delete_issue(hass, DOMAIN, issue_id)

    return _check


async def async_refresh_key(
    hass: HomeAssistant, entry: ConfigEntry, dev_id: str
) -> None:
    """Get a new local key from the cloud; warn the user if that is not possible."""
    old_key = entry.data[CONF_DEVICES].get(dev_id, {}).get(DEV_LOCAL_KEY)
    fetched = await async_refresh_from_cloud(hass, entry, {dev_id})
    new = next((d for d in fetched if d.get("id") == dev_id), None)
    if new is not None and new.get(DEV_LOCAL_KEY) != old_key:
        return  # new key stored, the device reconnects with it
    runtime: RuntimeData | None = getattr(entry, "runtime_data", None)
    if new is not None:
        reason = KEY_ISSUE_UNCHANGED
    elif runtime is not None and runtime.cloud_auth_failed:
        reason = KEY_ISSUE_LOGIN
    else:
        reason = KEY_ISSUE_CLOUD
    async_key_issue(hass, entry, dev_id, reason)


@callback
def _async_store_token(
    hass: HomeAssistant, entry: ConfigEntry, token: dict[str, Any]
) -> None:
    """Save a (refreshed) token in the entry."""
    if hass.config_entries.async_get_entry(entry.entry_id) is None:
        return
    if entry.data.get(CONF_TOKEN_INFO) != token:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_TOKEN_INFO: token}
        )


async def async_cloud_call(
    hass: HomeAssistant, entry: ConfigEntry, method: str, *args: Any
) -> Any:
    """Run a TuyaCloud method in the executor, safely.

    - one call at a time per entry;
    - a refreshed token is stored as soon as the SDK gets it (Tuya rotates
      the refresh token, losing it means "token is expired" forever);
    - an expired login stops all cloud calls and asks for a new QR login;
    - after any other error the cloud is left alone for a while.
    """
    runtime: RuntimeData | None = getattr(entry, "runtime_data", None)
    if runtime is not None:
        if runtime.cloud_auth_failed:
            raise CloudAuthError("Tuya login expired, a new QR login is needed")
        if time.monotonic() < runtime.cloud_paused_until:
            raise CloudError("Tuya cloud paused after a recent error")
    lock = runtime.cloud_lock if runtime is not None else asyncio.Lock()

    async with lock:
        token = dict(entry.data[CONF_TOKEN_INFO])
        user_code = entry.data[CONF_USER_CODE]
        terminal_id = entry.data[CONF_TERMINAL_ID]
        endpoint = entry.data[CONF_ENDPOINT]

        def on_refresh(new_token: dict[str, Any]) -> None:
            # Called in the executor thread by the SDK
            hass.loop.call_soon_threadsafe(_async_store_token, hass, entry, new_token)

        def run() -> tuple[TuyaCloud, Any]:
            cloud = TuyaCloud(user_code, terminal_id, endpoint, token, on_refresh)
            return cloud, getattr(cloud, method)(*args)

        try:
            cloud, result = await hass.async_add_executor_job(run)
        except CloudAuthError as err:
            if runtime is not None and not runtime.cloud_auth_failed:
                runtime.cloud_auth_failed = True
                _LOGGER.warning(
                    "Tuya login expired (%s): cloud access stopped. Local control "
                    "keeps working; log in again with the QR code to restore it",
                    err,
                )
                entry.async_start_reauth(hass)
            raise
        except CloudError:
            if runtime is not None:
                runtime.cloud_paused_until = time.monotonic() + CLOUD_ERROR_BACKOFF
            raise
        _async_store_token(hass, entry, cloud.token_info)
    return result


async def async_remove_deleted_devices(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove devices that are no longer in the Tuya account."""
    try:
        in_cloud = await async_cloud_call(hass, entry, "list_device_ids")
    except CloudError as err:
        _LOGGER.debug("Cannot check removed devices: %s", err)
        return
    configured = entry.data[CONF_DEVICES]
    removed = set(configured) - in_cloud
    if not removed:
        return
    _LOGGER.info(
        "Removing devices deleted from the Smart Life app: %s",
        ", ".join(configured[i].get("name", i) for i in removed),
    )
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_DEVICES: {i: c for i, c in configured.items() if i not in removed},
        },
    )
    hass.config_entries.async_schedule_reload(entry.entry_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow deleting a device from the UI (it stops being controlled)."""
    ids = {i for domain, i in device_entry.identifiers if domain == DOMAIN}
    configured = entry.data[CONF_DEVICES]
    if ids & configured.keys():
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_DEVICES: {i: c for i, c in configured.items() if i not in ids},
            },
        )
        hass.config_entries.async_schedule_reload(entry.entry_id)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: MyLocalTuyaConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        for device in entry.runtime_data.devices.values():
            if isinstance(device, TuyaLocalDevice):
                await device.async_stop()
        async_release_discovery(hass)
    return unloaded


async def async_refresh_from_cloud(
    hass: HomeAssistant, entry: ConfigEntry, only: set[str] | None = None
) -> list[dict]:
    """Download keys and DP tables again and store them in the entry.

    Returns the devices fetched from the cloud (all of them when `only` is
    None). Local data such as IP and protocol version is preserved.
    """
    try:
        fetched = await async_cloud_call(hass, entry, "fetch_devices", only)
    except CloudAuthError:
        return []  # already logged once, reauth started
    except CloudError as err:
        _LOGGER.warning("Tuya cloud refresh failed: %s", err)
        return []

    devices = dict(entry.data[CONF_DEVICES])
    for new in fetched:
        old = devices.get(new["id"])
        if old is None:
            continue
        merged = merge_device(new, old)
        devices[new["id"]] = merged
        runtime: RuntimeData | None = getattr(entry, "runtime_data", None)
        if runtime and (device := runtime.devices.get(new["id"])) is not None:
            device.async_update_config(merged)

    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_DEVICES: devices},
    )
    return fetched
