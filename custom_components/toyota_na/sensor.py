from datetime import datetime, timedelta, timezone
import logging
import re
from typing import Any, Union, cast

from toyota_na.vehicle.base_vehicle import ToyotaVehicle, VehicleFeatures
from toyota_na.vehicle.entity_types.ToyotaNumeric import ToyotaNumeric

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfLength
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import ev_codes
from .base_entity import ToyotaNABaseEntity
from .const import DOMAIN, SENSORS
from .coordinator import (
    CLOUD_CONNECTED,
    CLOUD_SERVICE_ERROR,
    CLOUD_SIGN_IN_REQUIRED,
    CLOUD_STATUSES,
    CLOUD_UNREACHABLE,
)

_LOGGER = logging.getLogger(__name__)

# Epoch values above this are milliseconds, not seconds: as seconds it would be
# the year 5138. The API is undocumented and has been inconsistent about units.
_EPOCH_MS_THRESHOLD = 1e11


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_devices: AddEntitiesCallback,
):
    """Set up the sensor platform."""
    sensors = []

    coordinator: DataUpdateCoordinator[list[ToyotaVehicle]] = hass.data[DOMAIN][
        config_entry.entry_id
    ]["coordinator"]

    for vehicle in coordinator.data:
        # Every vehicle, subscribed or not: it reports on the account's
        # connection to the cloud, not on anything the vehicle sends.
        sensors.append(
            ToyotaCloudConnectionSensor(
                coordinator, "cloud_connection", "Cloud connection", vehicle.vin
            )
        )
        for feature_sensor in SENSORS:
            feature = vehicle.features.get(
                cast(VehicleFeatures, feature_sensor["feature"])
            )

            entity_config = feature_sensor
            if entity_config and isinstance(feature, ToyotaNumeric):
                if vehicle.electric is False and cast(bool, entity_config["electric"]):
                    continue
                if vehicle.subscribed is False and cast(bool, entity_config["subscription"]):
                    continue

                # .get() rather than [] because not every sensor carries every
                # key: timestamps have a device_class and no unit or state_class.
                # Indexing here is what broke the previous attempt at this - one
                # missing key raised KeyError and took down the whole platform.
                if entity_config.get("device_class") == SensorDeviceClass.TIMESTAMP:
                    # Both timestamp classes match on device_class, so the table
                    # says which reading it holds. .get() because the existing
                    # epoch sensors do not carry the key.
                    timestamp_cls = (
                        ToyotaRelativeTimestampSensor
                        if entity_config.get("timestamp_from") == "minutes_remaining"
                        else ToyotaTimestampSensor
                    )
                    sensors.append(
                        timestamp_cls(
                            cast(VehicleFeatures, entity_config["feature"]),
                            cast(str, entity_config["icon"]),
                            coordinator,
                            entity_config["key"],
                            entity_config["name"],
                            vehicle.vin,
                        )
                    )
                    continue

                if entity_config.get("details"):
                    details_sensor = ToyotaDetailsSensor(
                        cast(VehicleFeatures, entity_config["feature"]),
                        cast(str, entity_config["icon"]),
                        coordinator,
                        entity_config["key"],
                        entity_config["name"],
                        vehicle.vin,
                    )
                    details_sensor._attr_entity_category = entity_config.get(
                        "entity_category"
                    )
                    sensors.append(details_sensor)
                    continue

                # "is not None", not truthiness: a table with nothing mapped
                # yet is an empty dict, which is falsy.
                if entity_config.get("decode") is not None:
                    code_sensor = ToyotaCodeSensor(
                        cast(VehicleFeatures, entity_config["feature"]),
                        cast(str, entity_config["icon"]),
                        entity_config["decode"],
                        coordinator,
                        entity_config["key"],
                        entity_config["name"],
                        vehicle.vin,
                        issue=entity_config.get("issue", 3),
                    )
                    code_sensor._attr_entity_category = entity_config.get(
                        "entity_category"
                    )
                    sensors.append(code_sensor)
                    continue

                numeric_sensor = ToyotaNumericSensor(
                    cast(VehicleFeatures, feature_sensor["feature"]),
                    cast(str, entity_config["icon"]),
                    cast(str, entity_config.get("unit", "")),
                    cast(SensorStateClass, entity_config.get("state_class")),
                    cast(SensorDeviceClass, entity_config.get("device_class")),
                    entity_config.get("entity_category"),
                    coordinator,
                    entity_config["key"],
                    entity_config["name"],
                    vehicle.vin,
                )
                # Only consulted when Home Assistant first creates the entity,
                # so turning a default off leaves existing installs as they are.
                numeric_sensor._attr_entity_registry_enabled_default = entity_config.get(
                    "enabled_default", True
                )
                sensors.append(numeric_sensor)

    async_add_devices(sensors, True)


class ToyotaTimestampSensor(ToyotaNABaseEntity):
    """A unix epoch reading rendered as an actual point in time.

    Reports an ISO 8601 string rather than a datetime object. These entities
    derive from CoordinatorEntity, not SensorEntity, so nothing converts a
    datetime for us -- str() on one yields a space separator that Home
    Assistant will not accept for a timestamp device class.
    """

    def __init__(self, vehicle_feature: VehicleFeatures, icon: str, *args: Any):
        super().__init__(*args)
        self._icon = icon
        self._vehicle_feature = vehicle_feature

    @property
    def icon(self) -> str:
        return self._icon

    @property
    def device_class(self):
        return SensorDeviceClass.TIMESTAMP

    def _to_datetime(self, value: float) -> "datetime | None":
        """Interpret the reading as a point in time. Overridden per source."""
        if value >= _EPOCH_MS_THRESHOLD:
            value /= 1000
        # Always UTC: the API gives no zone, and HA localizes for display.
        return datetime.fromtimestamp(value, tz=timezone.utc)

    @property
    def state(self):
        feat = cast(ToyotaNumeric, self.feature(self._vehicle_feature))
        if feat is None or feat.value is None:
            return None
        try:
            value = float(feat.value)
        except (TypeError, ValueError):
            _LOGGER.debug(
                "Non-numeric timestamp %r for %s", feat.value, self._attr_name
            )
            return None
        try:
            moment = self._to_datetime(value)
        except (OSError, OverflowError, ValueError):
            _LOGGER.debug(
                "Out-of-range timestamp %r for %s", feat.value, self._attr_name
            )
            return None
        return moment.isoformat() if moment is not None else None


class ToyotaRelativeTimestampSensor(ToyotaTimestampSensor):
    """A countdown in minutes rendered as the moment it lands on.

    The gateway reports how long a charge has left, not when it will finish.
    Home Assistant renders a TIMESTAMP as relative time, so deriving the moment
    turns "180 min" into "In 3 hours" and lets it count down on its own.

    The moment is anchored to the reading that produced it, and only recomputed
    when the vehicle reports a different number. Recomputing every poll looks
    right but is not: the vehicle updates its estimate less often than we poll,
    so "now + an unchanged 749 minutes" slid the finish time ten minutes later
    on every poll, writing a new state each time out of a reading that had not
    moved.

    There is no timestamp in the charge payload to anchor to instead, so the
    first poll that reports a new figure is taken as the moment it was measured.
    Worst case that is one poll interval stale, against an estimate usually
    hours long.
    """

    def __init__(self, *args: Any):
        super().__init__(*args)
        self._anchor_reading: float | None = None
        self._anchor_moment: "datetime | None" = None

    def _to_datetime(self, value: float) -> "datetime | None":
        if value != self._anchor_reading:
            self._anchor_reading = value
            self._anchor_moment = dt_util.utcnow() + timedelta(minutes=value)
        return self._anchor_moment

    @property
    def state(self):
        result = super().state
        if result is None:
            # Charging stopped. Drop the anchor so an identical reading later
            # is treated as new rather than reusing a moment already past.
            self._anchor_reading = None
            self._anchor_moment = None
        return result


class ToyotaCodeSensor(ToyotaNABaseEntity):
    """A status code shown as a label, keeping the code as an attribute.

    Decoding happens here rather than in the parser so the raw value is not
    destroyed on the way through. It is worth keeping: automations can key on a
    number that will not change when a label is reworded, and an unrecognised
    code is visible in the UI rather than only in the log.
    """

    def __init__(
        self,
        vehicle_feature: VehicleFeatures,
        icon: str,
        table: dict,
        *args: Any,
        issue: int = 3,
    ):
        super().__init__(*args)
        self._icon = icon
        self._table = table
        self._vehicle_feature = vehicle_feature
        # Where an unrecognised code is asked to be reported.
        self._issue = issue

    @property
    def icon(self) -> str:
        return self._icon

    @property
    def _raw(self):
        feat = cast(ToyotaNumeric, self.feature(self._vehicle_feature))
        return feat.value if feat is not None else None

    @property
    def state(self):
        # Names the entity in the unrecognised-code log, so the report points at
        # something the user can actually see.
        return ev_codes.decode(
            self._raw, self._table, self._attr_name or "code", self._issue
        )

    @property
    def extra_state_attributes(self):
        raw = self._raw
        if raw is None:
            return None
        attributes = {"code": raw}
        vehicle = self.vehicle
        details = getattr(vehicle, "health_details", {}) if vehicle else {}
        extra = details.get(self._vehicle_feature)
        if isinstance(extra, dict):
            reported = extra.get("last_reported")
            if reported:
                # The gateway sends seven fractional digits, which not every
                # parser accepts; trim to microseconds first.
                parsed = dt_util.parse_datetime(
                    re.sub(r"(\.\d{6})\d+", r"\1", str(reported))
                )
                attributes["last_reported"] = (
                    parsed.isoformat() if parsed else reported
                )
        return attributes


def _without_vin(value):
    """Drop any "vin" key, at any depth, from entries shown as attributes."""
    if isinstance(value, dict):
        return {k: _without_vin(v) for k, v in value.items() if k.lower() != "vin"}
    if isinstance(value, list):
        return [_without_vin(v) for v in value]
    return value


class ToyotaDetailsSensor(ToyotaNABaseEntity):
    """A count of entries, such as open recalls, with the entries as an attribute.

    The entries are passed through as the gateway sends them, minus any VIN:
    every report seen so far had none, so their fields are not known yet.
    """

    def __init__(self, vehicle_feature: VehicleFeatures, icon: str, *args: Any):
        super().__init__(*args)
        self._icon = icon
        self._vehicle_feature = vehicle_feature

    @property
    def icon(self) -> str:
        return self._icon

    @property
    def state(self):
        feat = cast(ToyotaNumeric, self.feature(self._vehicle_feature))
        return feat.value if feat is not None else None

    @property
    def extra_state_attributes(self):
        vehicle = self.vehicle
        details = getattr(vehicle, "health_details", {}) if vehicle else {}
        entries = details.get(self._vehicle_feature)
        return None if entries is None else {"entries": _without_vin(entries)}


class ToyotaNumericSensor(ToyotaNABaseEntity):
    _icon: str
    _vehicle_feature: VehicleFeatures

    def __init__(
        self,
        vehicle_feature: VehicleFeatures,
        icon: str,
        unit_of_measurement: str,
        state_class: Union[SensorStateClass, str],
        device_class: Union[SensorDeviceClass, str, None] = None,
        entity_category: Union[EntityCategory, None] = None,
        *args: Any,
    ):
        super().__init__(*args)
        self._icon = icon
        self._state_class = state_class
        self._device_class = device_class
        self._entity_category = entity_category
        self._unit_of_measurement = unit_of_measurement
        self._vehicle_feature = vehicle_feature

    @property
    def icon(self) -> str:
        # None lets Home Assistant use the device class icon, which for a
        # battery tracks the charge level instead of sitting static.
        return self._icon

    @property
    def state(self):
        feat = cast(ToyotaNumeric, self.feature(self._vehicle_feature))
        if not feat:
            return None
        value = feat.value
        # The API reports whole numbers as floats, so a range reads "233.0 mi".
        # Narrowing only when the fraction is zero keeps any real decimal the
        # backend might send, unlike pinning display precision to 0.
        if isinstance(value, float) and value.is_integer():
            return int(value)
        return value

    @property
    def device_class(self):
        return self._device_class

    @property
    def entity_category(self):
        return self._entity_category

    @property
    def state_class(self):
        return self._state_class

    @property
    def unit_of_measurement(self):

        # We need to poll the unit of measure from the service itself to ensure we're passing
        # the correct unit of measure to the sensor.
        if self._unit_of_measurement == "MI_OR_KM":
            feature = cast(ToyotaNumeric, self.feature(self._vehicle_feature))
            if hasattr(feature,'unit'):
                _unit = feature.unit
                if _unit == "mi":
                    return UnitOfLength.MILES
                elif _unit == "km":
                    return UnitOfLength.KILOMETERS

        # "" means no unit, and it has to become None. Home Assistant publishes
        # the attribute whenever this is not None, and the frontend reads the
        # presence of a unit as "this entity is numeric" - which draws a line
        # chart over states that are now words, plotting nothing.
        return self._unit_of_measurement or None


class ToyotaCloudConnectionSensor(ToyotaNABaseEntity, SensorEntity):
    """How the last read from the cloud went, for automations to act on.

    Every other reading goes unavailable while cloud reads fail, which says
    something is wrong but not what. This one stays available and names the
    failure, so an automation can tell a network drop from the service failing
    from a sign-in that needs the user (bhaggs/ha-toyota-na#29).

    It reports on the whole account, since one read covers every vehicle on
    it, but sits on each vehicle's device: that is where people look for it.
    While the integration is not loaded at all - setup retrying, or a sign-in
    needed before setup could finish - it has no state and shows unavailable.
    """

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(CLOUD_STATUSES)
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # For the state labels only: the name is set explicitly.
    _attr_translation_key = "cloud_connection"

    _ICONS = {
        CLOUD_CONNECTED: "mdi:cloud-check-outline",
        CLOUD_UNREACHABLE: "mdi:cloud-off-outline",
        CLOUD_SERVICE_ERROR: "mdi:cloud-alert-outline",
        CLOUD_SIGN_IN_REQUIRED: "mdi:account-alert-outline",
    }

    @property
    def available(self) -> bool:
        # The point of it: still reporting when every reading has gone
        # unavailable.
        return True

    @property
    def native_value(self) -> str:
        return getattr(self.coordinator, "cloud_status", CLOUD_CONNECTED)

    @property
    def icon(self) -> str:
        return self._ICONS.get(self.native_value, "mdi:cloud-question-outline")
