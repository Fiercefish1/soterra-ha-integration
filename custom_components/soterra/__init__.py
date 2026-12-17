"""Soterra Home Assistant Integration — device-centric integration.

Monitors HA devices (not raw entities) that contain safety-related sensors.
Sends device-grouped discovery payloads and per-entity state updates to the
Soterra webhook.

Setup flow:
1. User pastes webhook URL
2. Integration auto-discovers devices with safety entities
3. User selects which devices to monitor (sees device names, not entity IDs)
4. Discovery sends device-centric payload (device → entities)
5. State changes push per-entity for real-time responsiveness
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import Event, HomeAssistant, ServiceCall, State, callback
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from .config_flow import discover_safety_devices
from .const import (
    CONF_DEVICES,
    CONF_WEBHOOK_URL,
    DISCOVERY_DELAY,
    DOMAIN,
    EXTRA_DEVICE_CLASSES,
    SAFETY_DEVICE_CLASSES,
    SIGNAL_PUBLISH,
    SYNC_INTERVAL_MINUTES,
    WEBHOOK_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)

type SoterraConfigEntry = ConfigEntry

SERVICE_SEND_HEARTBEAT = "send_heartbeat"


# =========================================================================
# Setup / Teardown
# =========================================================================


async def async_setup_entry(hass: HomeAssistant, entry: SoterraConfigEntry) -> bool:
    """Set up Soterra from a config entry."""
    webhook_url: str = entry.data[CONF_WEBHOOK_URL]
    selected_device_ids: list[str] = entry.options.get(CONF_DEVICES, [])

    hass.data.setdefault(DOMAIN, {})

    # Resolve all trackable entity IDs from selected devices. This may be empty
    # (no devices selected, or selected devices have no safety entities) — we
    # still set up the heartbeat and status sensor so the backend gets a
    # liveness ping and the user can see the integration's publish state.
    entity_ids = (
        _resolve_entity_ids(hass, selected_device_ids)
        if selected_device_ids
        else []
    )

    if not selected_device_ids:
        _LOGGER.warning("Soterra: no devices selected; heartbeat only")
    elif not entity_ids:
        _LOGGER.warning(
            "Soterra: selected devices have no trackable entities; heartbeat only"
        )

    _LOGGER.info(
        "Soterra: monitoring %d devices (%d entities)",
        len(selected_device_ids),
        len(entity_ids),
    )

    # Map each device to its Z-Wave JS "Last seen" sensor, if it has one.
    # Sleepy Z-Wave devices (e.g. ZCOMBO smoke/CO alarms) wake up hourly but
    # only send a Wake Up Notification, which updates no value entity, so
    # last_seen is the only thing in HA that moves on those check-ins.
    last_seen_by_device = _resolve_last_seen_entities(hass, selected_device_ids)

    # Initialise runtime state (publish tracking consumed by the sensor).
    runtime: dict[str, Any] = {
        "device_ids": selected_device_ids,
        "last_seen_by_device": last_seen_by_device,
        "last_publish": None,
        "last_payload_type": None,
        "last_publish_count": 0,
    }
    hass.data[DOMAIN][entry.entry_id] = runtime

    # Register state listeners (only when there are entities to track).
    if entity_ids:
        runtime["unsub"] = _register_listeners(
            hass, entry, webhook_url, entity_ids
        )
    if entity_ids and last_seen_by_device:
        runtime["unsub_last_seen"] = _register_last_seen_listeners(
            hass, entry, webhook_url, entity_ids, last_seen_by_device
        )

    # Register hourly heartbeat / state sync — always, even with no entities.
    # Must be an async callback so HA awaits it on the event loop; a sync
    # callback would be dispatched via the executor thread pool, and the
    # thread-safety check in hass.async_create_task would kill every tick
    # before _send_periodic_sync ever ran.
    async def _heartbeat_tick(_now: datetime) -> None:
        await _send_periodic_sync(hass, entry, webhook_url, entity_ids)

    runtime["unsub_interval"] = async_track_time_interval(
        hass,
        _heartbeat_tick,
        timedelta(minutes=SYNC_INTERVAL_MINUTES),
    )

    # Send discovery (only when devices are selected).
    if selected_device_ids:
        if hass.is_running:
            entry.async_create_background_task(
                hass,
                _delayed_discovery(hass, entry, webhook_url, selected_device_ids),
                name="soterra_initial_discovery",
            )
        else:
            async def _on_start(_event: Event) -> None:
                await _delayed_discovery(
                    hass, entry, webhook_url, selected_device_ids
                )

            unsub_start = hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, _on_start
            )

            @callback
            def _cleanup_start_listener() -> None:
                # async_listen_once self-removes when the event fires; if
                # the entry unloads after that, calling unsub() raises
                # ValueError. Swallow it — the listener is already gone.
                try:
                    unsub_start()
                except (ValueError, KeyError):
                    pass

            entry.async_on_unload(_cleanup_start_listener)

    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    # Register the on-demand heartbeat service once (idempotent across entries).
    if not hass.services.has_service(DOMAIN, SERVICE_SEND_HEARTBEAT):
        async def _service_send_heartbeat(_call: ServiceCall) -> None:
            """Fire a heartbeat for every loaded Soterra config entry."""
            for entry_id in list(hass.data.get(DOMAIN, {})):
                cfg = hass.config_entries.async_get_entry(entry_id)
                if cfg is None:
                    continue
                url = cfg.data.get(CONF_WEBHOOK_URL)
                if not url:
                    continue
                eids = _resolve_entity_ids(
                    hass, cfg.options.get(CONF_DEVICES, [])
                )
                await _send_periodic_sync(hass, cfg, url, eids)

        hass.services.async_register(
            DOMAIN, SERVICE_SEND_HEARTBEAT, _service_send_heartbeat
        )

    # Register sensor platform
    await hass.config_entries.async_forward_entry_setups(entry, ["sensor"])

    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: SoterraConfigEntry
) -> bool:
    """Unload."""
    data = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if data:
        if "unsub" in data:
            data["unsub"]()
        if "unsub_last_seen" in data:
            data["unsub_last_seen"]()
        if "unsub_interval" in data:
            data["unsub_interval"]()
    await hass.config_entries.async_unload_platforms(entry, ["sensor"])
    return True


async def _async_options_updated(
    hass: HomeAssistant, entry: SoterraConfigEntry
) -> None:
    """Handle device list change — reload."""
    _LOGGER.info("Soterra: device selection changed, reloading")
    await hass.config_entries.async_reload(entry.entry_id)


# =========================================================================
# Entity resolution
# =========================================================================


def _resolve_entity_ids(
    hass: HomeAssistant, device_ids: list[str]
) -> list[str]:
    """Resolve all trackable entity IDs from a list of HA device IDs."""
    ent_reg = er.async_get(hass)
    entity_ids: list[str] = []

    device_id_set = set(device_ids)
    for entry in ent_reg.entities.values():
        if entry.disabled or entry.device_id not in device_id_set:
            continue

        state = hass.states.get(entry.entity_id)
        device_class = (
            state.attributes.get("device_class")
            if state
            else entry.original_device_class
        )

        is_safety = (
            entry.domain == "binary_sensor"
            and device_class in SAFETY_DEVICE_CLASSES
        )
        is_extra = device_class in EXTRA_DEVICE_CLASSES

        if is_safety or is_extra:
            entity_ids.append(entry.entity_id)

    return entity_ids


def _resolve_last_seen_entities(
    hass: HomeAssistant, device_ids: list[str]
) -> dict[str, str]:
    """Map device_id -> its Z-Wave JS "Last seen" sensor entity_id.

    Only Z-Wave JS devices have one. Devices whose sensor is disabled are
    left out with a warning: without it their hourly wake-ups are invisible.
    """
    ent_reg = er.async_get(hass)
    device_id_set = set(device_ids)
    result: dict[str, str] = {}

    for entry in ent_reg.entities.values():
        if (
            entry.platform != "zwave_js"
            or entry.domain != "sensor"
            or entry.device_id not in device_id_set
            or not (
                entry.translation_key == "last_seen"
                or str(entry.unique_id).endswith(".statistics_last_seen")
            )
        ):
            continue
        if entry.disabled:
            _LOGGER.warning(
                "Soterra: %s is disabled; enable it so Soterra sees this "
                "device's wake-ups between value reports",
                entry.entity_id,
            )
            continue
        result[entry.device_id] = entry.entity_id

    return result


# =========================================================================
# State change listeners
# =========================================================================


@callback
def _register_listeners(
    hass: HomeAssistant,
    entry: SoterraConfigEntry,
    webhook_url: str,
    entity_ids: list[str],
) -> callback:
    """Register listeners for all tracked entities."""

    async def _state_changed(event: Event) -> None:
        new_state: State | None = event.data.get("new_state")
        old_state: State | None = event.data.get("old_state")
        if new_state is None:
            return
        if old_state is not None and old_state.state == new_state.state:
            return

        entity_id = event.data.get("entity_id", "")
        _LOGGER.debug("Soterra state: %s → %s", entity_id, new_state.state)
        await _send_state_update(hass, entry, webhook_url, entity_id, new_state)

    return async_track_state_change_event(hass, entity_ids, _state_changed)


@callback
def _register_last_seen_listeners(
    hass: HomeAssistant,
    entry: SoterraConfigEntry,
    webhook_url: str,
    entity_ids: list[str],
    last_seen_by_device: dict[str, str],
) -> callback:
    """Send a liveness update whenever a device's Last seen sensor moves.

    Re-sends the device's tracked entities with the new ``device_last_seen``
    so the backend can see wake-up heartbeats that change no entity value.
    """
    device_by_last_seen = {v: k for k, v in last_seen_by_device.items()}
    ent_reg = er.async_get(hass)
    entities_by_device: dict[str, list[str]] = {}
    for entity_id in entity_ids:
        ent = ent_reg.async_get(entity_id)
        if ent and ent.device_id in last_seen_by_device:
            entities_by_device.setdefault(ent.device_id, []).append(entity_id)

    async def _last_seen_changed(event: Event) -> None:
        new_state: State | None = event.data.get("new_state")
        old_state: State | None = event.data.get("old_state")
        if new_state is None or new_state.state in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        ):
            return
        if old_state is not None and old_state.state == new_state.state:
            return

        device_id = device_by_last_seen.get(event.data.get("entity_id", ""))
        tracked = entities_by_device.get(device_id or "", [])
        if not tracked:
            return
        _LOGGER.debug(
            "Soterra liveness: device %s last seen %s", device_id, new_state.state
        )
        await _send_liveness_update(hass, entry, webhook_url, tracked)

    return async_track_state_change_event(
        hass, list(device_by_last_seen), _last_seen_changed
    )


# =========================================================================
# Publish tracking
# =========================================================================


@callback
def _record_publish(
    hass: HomeAssistant,
    entry: SoterraConfigEntry,
    payload_type: str,
    count: int,
) -> None:
    """Record a successful publish and notify the status sensor."""
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if runtime is None:
        return
    runtime["last_publish"] = dt_util.utcnow()
    runtime["last_payload_type"] = payload_type
    runtime["last_publish_count"] = count
    async_dispatcher_send(hass, f"{SIGNAL_PUBLISH}_{entry.entry_id}")


def _ha_version(hass: HomeAssistant) -> str:
    """Return the Home Assistant version, or 'unknown'."""
    try:
        return hass.config.version or "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


# =========================================================================
# Webhook payloads
# =========================================================================


_STATE_ATTRIBUTES = (
    "battery_level",
    "device_class",
    "friendly_name",
    "tampered",
    "signal_strength",
    "unit_of_measurement",
)


def _last_reported(state: State) -> datetime:
    """Return when HA last heard from the entity.

    ``State.last_reported`` (HA >= 2024.3) moves on every report, even when
    the value is unchanged. Older cores lack it, so fall back to
    ``last_updated`` (moves on any state or attribute change).
    """
    return getattr(state, "last_reported", None) or state.last_updated


def _device_last_seen(hass: HomeAssistant, entity_id: str) -> str | None:
    """Return when the radio last heard from the entity's device, or None.

    Read from the device's Z-Wave JS "Last seen" sensor (ISO 8601 string).
    None for non-Z-Wave devices, or when the sensor has no value yet.
    """
    ent = er.async_get(hass).async_get(entity_id)
    if ent is None or ent.device_id is None:
        return None
    for runtime in hass.data.get(DOMAIN, {}).values():
        last_seen_eid = runtime.get("last_seen_by_device", {}).get(ent.device_id)
        if last_seen_eid:
            state = hass.states.get(last_seen_eid)
            if state and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                return state.state
            return None
    return None


def _entity_payload(
    hass: HomeAssistant, entity_id: str, state: State
) -> dict[str, Any]:
    """Build the per-entity dict shared by state_update and heartbeat payloads.

    ``last_reported`` lets the backend tell a silent device from a healthy
    one: heartbeats re-send HA's cached state, and ``last_changed`` only moves
    when the value changes. ``unavailable`` is passed through as-is, with an
    explicit ``available`` flag for convenience.

    ``device_last_seen`` is when the radio last heard from the device at all,
    including wake-ups that change no entity (Z-Wave JS only, else null).
    """
    attrs = state.attributes
    return {
        "entity_id": entity_id,
        "state": state.state,
        "available": state.state != STATE_UNAVAILABLE,
        "attributes": {k: attrs[k] for k in _STATE_ATTRIBUTES if k in attrs},
        "last_changed": state.last_changed.isoformat(),
        "last_updated": state.last_updated.isoformat(),
        "last_reported": _last_reported(state).isoformat(),
        "device_last_seen": _device_last_seen(hass, entity_id),
    }


async def _delayed_discovery(
    hass: HomeAssistant,
    entry: SoterraConfigEntry,
    webhook_url: str,
    device_ids: list[str],
) -> None:
    """Wait briefly then send device-centric discovery."""
    await asyncio.sleep(DISCOVERY_DELAY)
    await _send_discovery(hass, entry, webhook_url, device_ids)


async def _send_discovery(
    hass: HomeAssistant,
    entry: SoterraConfigEntry,
    webhook_url: str,
    device_ids: list[str],
) -> None:
    """Send a device-centric discovery payload."""
    all_devices = await hass.async_add_executor_job(
        discover_safety_devices, hass
    )

    payload_devices: list[dict[str, Any]] = []
    for dev_id in device_ids:
        info = all_devices.get(dev_id)
        if not info:
            continue

        entities_out: list[dict[str, Any]] = []
        for e in info["entities"]:
            entity_id = e["entity_id"]
            area_entry = None
            try:
                ent_reg = er.async_get(hass)
                ent_entry = ent_reg.async_get(entity_id)
                if ent_entry:
                    if ent_entry.area_id:
                        area_reg = ar.async_get(hass)
                        area_entry = area_reg.async_get_area(ent_entry.area_id)
                    elif ent_entry.device_id:
                        dev_reg = dr.async_get(hass)
                        dev_entry = dev_reg.async_get(ent_entry.device_id)
                        if dev_entry and dev_entry.area_id:
                            area_reg = ar.async_get(hass)
                            area_entry = area_reg.async_get_area(dev_entry.area_id)
            except Exception:
                pass

            entity_area = (
                area_entry.name if area_entry else info["area"]
            )
            entities_out.append(
                {
                    "entity_id": e["entity_id"],
                    "device_class": e["device_class"],
                    "friendly_name": e["friendly_name"],
                    "state": e["state"],
                    "unit": e.get("unit", ""),
                    "area": entity_area,
                }
            )

        payload_devices.append(
            {
                "device_id": dev_id,
                "device_name": info["name"],
                "manufacturer": info["manufacturer"],
                "model": info["model"],
                "area": info["area"],
                "entities": entities_out,
            }
        )

    payload = {
        "type": "discovery",
        "ha_version": _ha_version(hass),
        "devices": payload_devices,
    }

    ok = await _post_webhook(webhook_url, payload)
    if ok:
        _record_publish(hass, entry, "discovery", len(payload_devices))
        _LOGGER.info("Soterra discovery: %d devices sent", len(payload_devices))
    else:
        _LOGGER.error("Soterra discovery failed")


async def _send_state_update(
    hass: HomeAssistant,
    entry: SoterraConfigEntry,
    webhook_url: str,
    entity_id: str,
    new_state: State,
) -> None:
    """Send a real-time per-entity state update."""
    payload = {
        "type": "state_update",
        "devices": [_entity_payload(hass, entity_id, new_state)],
    }

    if await _post_webhook(webhook_url, payload):
        _record_publish(hass, entry, "state_update", 1)


async def _send_liveness_update(
    hass: HomeAssistant,
    entry: SoterraConfigEntry,
    webhook_url: str,
    entity_ids: list[str],
) -> None:
    """Send one device's entities after a wake-up with no value change.

    Same shape as a state_update, tagged ``liveness: True``. Entity values
    are HA's cached state; ``device_last_seen`` carries the new check-in.
    """
    devices = [
        _entity_payload(hass, entity_id, state)
        for entity_id in entity_ids
        if (state := hass.states.get(entity_id)) is not None
    ]
    if not devices:
        return

    payload = {
        "type": "state_update",
        "liveness": True,
        "devices": devices,
    }

    if await _post_webhook(webhook_url, payload):
        _record_publish(hass, entry, "liveness", len(devices))


async def _send_periodic_sync(
    hass: HomeAssistant,
    entry: SoterraConfigEntry,
    webhook_url: str,
    entity_ids: list[str],
) -> None:
    """Send a heartbeat carrying the current state of all tracked entities.

    Always sends — even with zero entities — so the backend gets a regular
    liveness ping for the integration. Tagged with ``heartbeat: True`` and
    integration metadata so the backend can distinguish it from a real-time
    state change while keeping the same ``state_update`` payload shape.
    """
    devices: list[dict[str, Any]] = []

    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        if state is None:
            continue

        devices.append(_entity_payload(hass, entity_id, state))

    # Logged at INFO so the user can see every attempt — distinguishes
    # "task not firing" (no log line) from "task firing but POST failing"
    # (line + WARNING below).
    _LOGGER.info(
        "Soterra heartbeat firing: %d entities (entry %s)",
        len(devices),
        entry.entry_id,
    )

    payload = {
        "type": "state_update",
        "heartbeat": True,
        "integration": {
            "entry_id": entry.entry_id,
            "device_count": len(entry.options.get(CONF_DEVICES, [])),
            "entity_count": len(devices),
            "ha_version": _ha_version(hass),
        },
        "devices": devices,
    }

    ok = await _post_webhook(webhook_url, payload)
    if ok:
        _record_publish(hass, entry, "heartbeat", len(devices))
        _LOGGER.info("Soterra heartbeat sent: %d entities", len(devices))
    else:
        _LOGGER.warning("Soterra heartbeat failed")


async def _post_webhook(url: str, payload: dict[str, Any]) -> bool:
    """Post JSON to Soterra webhook."""
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                url,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=WEBHOOK_TIMEOUT),
            ) as resp:
                if resp.status >= 400:
                    body = await resp.text()
                    _LOGGER.warning("Soterra webhook %d: %s", resp.status, body)
                    return False
                return True
    except aiohttp.ClientError as err:
        _LOGGER.error("Soterra webhook error: %s", err)
        return False
    except TimeoutError:
        _LOGGER.error("Soterra webhook timeout")
        return False
