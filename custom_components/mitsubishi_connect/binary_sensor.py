"""Binary sensor entities for Mitsubishi Connect."""

from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import MitsubishiConnectCoordinator
from .entity import MitsubishiVehicleEntity

# The backend keeps reporting isEngineOn for hours after a remote start ends,
# so "on" is trusted only this long after fresh evidence the engine started.
ENGINE_RUN_WINDOW = timedelta(minutes=15)

DOOR_POSITIONS: list[tuple[str, str, BinarySensorDeviceClass]] = [
    ("doorFrontLeft", "Front Left Door", BinarySensorDeviceClass.DOOR),
    ("doorFrontRight", "Front Right Door", BinarySensorDeviceClass.DOOR),
    ("doorRearLeft", "Rear Left Door", BinarySensorDeviceClass.DOOR),
    ("doorRearRight", "Rear Right Door", BinarySensorDeviceClass.DOOR),
    ("doorHood", "Hood", BinarySensorDeviceClass.OPENING),
    ("doorTrunk", "Trunk", BinarySensorDeviceClass.OPENING),
]

DOOR_TRANSLATION_KEYS: dict[str, str] = {
    "doorFrontLeft": "front_left_door",
    "doorFrontRight": "front_right_door",
    "doorRearLeft": "rear_left_door",
    "doorRearRight": "rear_right_door",
    "doorHood": "hood",
    "doorTrunk": "trunk",
}
WARNING_TRANSLATION_KEYS: dict[str, str] = {
    "breakWarn": "brake_warning",
    "engineOilWarn": "engine_oil_warning",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: MitsubishiConnectCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[BinarySensorEntity] = []
    for vin, state in coordinator.data.items():
        entities.append(MitsubishiEngineRunningSensor(coordinator, vin))
        entities.append(MitsubishiHeadlightsSensor(coordinator, vin))
        entities.append(MitsubishiWarningSensor(coordinator, vin, "breakWarn", "Brake Warning"))
        entities.append(
            MitsubishiWarningSensor(coordinator, vin, "engineOilWarn", "Engine Oil Warning")
        )
        for pos_key, label, dev_class in DOOR_POSITIONS:
            entities.append(MitsubishiDoorSensor(coordinator, vin, pos_key, label, dev_class))

        if state.is_phev:
            entities.append(MitsubishiPluggedInSensor(coordinator, vin))
            entities.append(MitsubishiChargingSensor(coordinator, vin))

        # Dynamically expose window sensors if the vehicle reports windowStatus in VSR
        vstatus = ((state.vsr.get("data") or {}).get("vehicleStatus")) or {}
        windows = ((vstatus.get("windowStatus") or {}).get("windows")) or []
        for idx, item in enumerate(windows):
            pos = (item.get("position") or {}).get("displayMessage") or f"window_{idx}"
            entities.append(MitsubishiWindowSensor(coordinator, vin, pos))

    async_add_entities(entities)


class MitsubishiEngineRunningSensor(MitsubishiVehicleEntity, BinarySensorEntity):
    _attr_name = "Engine"
    _attr_translation_key = "engine_running"
    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_icon = "mdi:engine"

    def __init__(self, coordinator: MitsubishiConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "engine_running")

    _unsub_expiry: CALLBACK_TYPE | None = None

    def _started_at(self) -> datetime | None:
        times = [
            t
            for t in (
                self.vehicle.last_confirmed.get("start_engine"),
                self.vehicle.engine_on_detected,
            )
            if t is not None
        ]
        return max(times) if times else None

    @property
    def is_on(self) -> bool | None:
        val = self.vehicle.engine.get("isEngineOn")
        if val is None:
            return None
        if not val:
            return False
        started = self._started_at()
        return started is not None and dt_util.utcnow() - started < ENGINE_RUN_WINDOW

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._cancel_expiry)
        self._schedule_expiry()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._schedule_expiry()
        super()._handle_coordinator_update()

    @callback
    def _cancel_expiry(self) -> None:
        if self._unsub_expiry is not None:
            self._unsub_expiry()
            self._unsub_expiry = None

    @callback
    def _schedule_expiry(self) -> None:
        self._cancel_expiry()
        started = self._started_at()
        if started is None:
            return
        remaining = (started + ENGINE_RUN_WINDOW - dt_util.utcnow()).total_seconds()
        if remaining > 0:
            self._unsub_expiry = async_call_later(self.hass, remaining + 1, self._expired)

    @callback
    def _expired(self, _now: datetime) -> None:
        self._unsub_expiry = None
        self.async_write_ha_state()


class MitsubishiDoorSensor(MitsubishiVehicleEntity, BinarySensorEntity):
    def __init__(
        self,
        coordinator: MitsubishiConnectCoordinator,
        vin: str,
        position_key: str,
        label: str,
        device_class: BinarySensorDeviceClass,
    ) -> None:
        super().__init__(coordinator, vin, f"door_{position_key}")
        self._pos_key = position_key
        self._attr_name = label
        self._attr_device_class = device_class
        self._attr_translation_key = DOOR_TRANSLATION_KEYS.get(position_key)

    @property
    def is_on(self) -> bool | None:
        vstatus = ((self.vehicle.vsr.get("data") or {}).get("vehicleStatus")) or {}
        doors = ((vstatus.get("doorStatus") or {}).get("doors")) or []
        for door in doors:
            pos = (door.get("position") or {}).get("displayMessage")
            if pos == self._pos_key:
                val = (door.get("state") or {}).get("value")
                if val is None:
                    return None
                return str(val) != "0"
        return None


class MitsubishiWindowSensor(MitsubishiVehicleEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.WINDOW

    def __init__(
        self, coordinator: MitsubishiConnectCoordinator, vin: str, position_key: str
    ) -> None:
        super().__init__(coordinator, vin, f"window_{position_key}")
        self._pos_key = position_key
        self._attr_name = position_key.replace("_", " ").title()
        self._attr_translation_key = "window"

    @property
    def is_on(self) -> bool | None:
        vstatus = ((self.vehicle.vsr.get("data") or {}).get("vehicleStatus")) or {}
        windows = ((vstatus.get("windowStatus") or {}).get("windows")) or []
        for win in windows:
            pos = (win.get("position") or {}).get("displayMessage")
            if pos == self._pos_key:
                val = (win.get("state") or {}).get("value")
                if val is None:
                    return None
                return str(val) != "0"
        return None


class MitsubishiHeadlightsSensor(MitsubishiVehicleEntity, BinarySensorEntity):
    _attr_name = "Headlights"
    _attr_translation_key = "headlights"
    _attr_device_class = BinarySensorDeviceClass.LIGHT
    _attr_icon = "mdi:car-light-high"

    def __init__(self, coordinator: MitsubishiConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "headlights")

    @property
    def is_on(self) -> bool | None:
        vstatus = ((self.vehicle.vsr.get("data") or {}).get("vehicleStatus")) or {}
        lights = ((vstatus.get("lightStatus") or {}).get("lights")) or []
        for light in lights:
            state = light.get("state") or {}
            msg = str(state.get("displayMessage") or "").lower()
            if "off" in msg:
                return False
            if "on" in msg:
                return True
        return None


class MitsubishiWarningSensor(MitsubishiVehicleEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(
        self,
        coordinator: MitsubishiConnectCoordinator,
        vin: str,
        diag_key: str,
        label: str,
    ) -> None:
        super().__init__(coordinator, vin, f"warning_{diag_key}")
        self._diag_key = diag_key
        self._attr_name = label
        self._attr_translation_key = WARNING_TRANSLATION_KEYS.get(diag_key)

    @property
    def is_on(self) -> bool | None:
        diag = ((self.vehicle.vsr.get("data") or {}).get("diagnostic")) or {}
        metric = diag.get(self._diag_key)
        if not isinstance(metric, dict):
            return None
        warn = metric.get("warning")
        if warn is not None:
            return str(warn).lower() == "true"
        val = metric.get("value")
        return str(val) != "0" if val is not None else None


class MitsubishiPluggedInSensor(MitsubishiVehicleEntity, BinarySensorEntity):
    """Charging cable connected (PHEV/EV only)."""

    _attr_name = "Charging Cable"
    _attr_translation_key = "charging_cable"
    _attr_device_class = BinarySensorDeviceClass.PLUG

    def __init__(self, coordinator: MitsubishiConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "charging_cable")

    @property
    def is_on(self) -> bool | None:
        value = self.vehicle.charge.get("isPluggedIn")
        return bool(value) if value is not None else None


class MitsubishiChargingSensor(MitsubishiVehicleEntity, BinarySensorEntity):
    """Traction battery actively charging (PHEV/EV only)."""

    _attr_name = "Charging"
    _attr_translation_key = "charging"
    _attr_device_class = BinarySensorDeviceClass.BATTERY_CHARGING

    def __init__(self, coordinator: MitsubishiConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "charging")

    @property
    def is_on(self) -> bool | None:
        value = self.vehicle.charge.get("isRealCharging")
        return bool(value) if value is not None else None
