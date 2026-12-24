import logging

from .oneapi import OneAuth, OneClient, TokenRefreshError, get_brand

# Patch base_vehicle
import toyota_na.vehicle.base_vehicle
from .patch_base_vehicle import ApiVehicleGeneration
toyota_na.vehicle.base_vehicle.ApiVehicleGeneration = ApiVehicleGeneration
from .patch_base_vehicle import VehicleFeatures
toyota_na.vehicle.base_vehicle.VehicleFeatures = VehicleFeatures
from .patch_base_vehicle import RemoteRequestCommand
toyota_na.vehicle.base_vehicle.RemoteRequestCommand = RemoteRequestCommand
from .patch_base_vehicle import ToyotaVehicle
toyota_na.vehicle.base_vehicle.ToyotaVehicle = ToyotaVehicle

# Patch seventeen_cy_plus
from toyota_na.vehicle.vehicle_generations.seventeen_cy_plus import SeventeenCYPlusToyotaVehicle
from .patch_seventeen_cy_plus import SeventeenCYPlusToyotaVehicle
toyota_na.vehicle.vehicle_generations.seventeen_cy_plus.SeventeenCYPlusToyotaVehicle = SeventeenCYPlusToyotaVehicle

# Patch seventeen_cy
from toyota_na.vehicle.vehicle_generations.seventeen_cy import SeventeenCYToyotaVehicle
from .patch_seventeen_cy import SeventeenCYToyotaVehicle
toyota_na.vehicle.vehicle_generations.seventeen_cy.SeventeenCYToyotaVehicle = SeventeenCYToyotaVehicle

from toyota_na.exceptions import AuthError
from toyota_na.vehicle.base_vehicle import RemoteRequestCommand, ToyotaVehicle

#Patch get_vehicles
from .patch_vehicle import get_vehicles
#from toyota_na.vehicle.vehicle import get_vehicles

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import config_validation as cv, device_registry as dr, service
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import UpdateFailed

try:
    from homeassistant.helpers.update_coordinator import UpdateFailedUnreachable
except ImportError:  # Home Assistant before 2026.12
    UpdateFailedUnreachable = UpdateFailed

from .websocket_handler import ToyotaWebSocketHandler

from .const import (
    BRAND,
    COMMAND_MAP,
    DOMAIN,
    ENGINE_START,
    ENGINE_STOP,
    HAZARDS_ON,
    HAZARDS_OFF,
    DOOR_LOCK,
    DOOR_UNLOCK,
    POLL_VEHICLE,
    REFRESH,
    SEND_COMMAND,
)
from .coordinator import ToyotaCoordinator, is_connection_error
from .polling import (
    async_poll_now,
    fetch_interval,
    poll_due,
    poll_interval,
)

_LOGGER = logging.getLogger(__name__)
PLATFORMS = ["binary_sensor", "button", "device_tracker", "lock", "sensor", "switch"]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

async def async_setup(hass: HomeAssistant, _processed_config) -> bool:
    @service.verify_domain_control(DOMAIN)
    async def async_service_handle(service_call: ServiceCall) -> None:
        """Handle dispatched services."""

        device_registry = dr.async_get(hass)
        device = device_registry.async_get(service_call.data["vehicle"])
        remote_action = service_call.service

        if device is None:
            _LOGGER.warning("Device does not exist")
            return

        # A device belongs to exactly one config entry. The plural
        # config_entries is deprecated and stops working in Home Assistant
        # 2027.10.
        entry_data = hass.data.get(DOMAIN, {}).get(device.config_entry_id)
        if entry_data is None:
            _LOGGER.warning("Config entry not found")
            return

        coordinator = entry_data.get("coordinator")
        if coordinator is None:
            _LOGGER.warning("Coordinator not found")
            return

        if coordinator.data is None:
            _LOGGER.warning("No coordinator data")
            return

        # Re-reading the cloud needs no vehicle and no subscription, so it is
        # answered before any of the per-vehicle work below.
        if remote_action == REFRESH:
            _LOGGER.info("Handling service call %s", remote_action)
            # Credit this call if the refresh brings a new report from the
            # vehicle it named. Held on the coordinator, because the refresh is
            # debounced and may run late.
            coordinator.async_set_cause(
                [ident[1] for ident in device.identifiers if ident[0] == DOMAIN],
                service_call.context,
            )
            await coordinator.async_request_refresh()
            return

        for identifier in device.identifiers:
            if identifier[0] == DOMAIN:

                vin = identifier[1]
                for vehicle in coordinator.data:
                    if vehicle.vin != vin or not vehicle.subscribed:
                        continue
                    if remote_action == POLL_VEHICLE:
                        # Deliberately not gated on the poll interval: an
                        # explicit call is not a scheduled wake. It does record
                        # the poll, so it defers the next scheduled one - and
                        # its context, so Activity details credits the caller.
                        await async_poll_now(
                            hass,
                            coordinator.config_entry,
                            coordinator,
                            [vehicle],
                            context=service_call.context,
                        )
                    else:
                        await vehicle.send_command(COMMAND_MAP[remote_action])
                    break

                # Masked: HA logs at INFO by default and these get pasted into
                # public support threads. Last 4 is enough to tell cars apart.
                _LOGGER.info(
                    "Handling service call %s for vehicle ...%s", remote_action, vin[-4:]
                )

        return

    @service.verify_domain_control(DOMAIN)
    async def async_send_command(service_call: ServiceCall) -> None:
        """Send a raw command string to the vehicle.

        Diagnostic escape hatch. The gateway's command vocabulary is
        undocumented and differs between brands - Subaru's app offers a lights
        control whose command string is not in any list we have - so this exists
        to identify one without shipping a release per guess. An unrecognised
        command comes back as HTTP 400, which is the signal you are after.
        """
        device_registry = dr.async_get(hass)
        device = device_registry.async_get(service_call.data["vehicle"])
        command = service_call.data["command"]

        if device is None:
            raise HomeAssistantError("Vehicle device not found")

        entry_data = hass.data.get(DOMAIN, {}).get(device.config_entry_id)
        if entry_data:
            client = entry_data["toyota_na_client"]
            for identifier in device.identifiers:
                if identifier[0] != DOMAIN:
                    continue
                vin = identifier[1]
                _LOGGER.info(
                    "Sending raw command %r to vehicle ...%s", command, vin[-4:]
                )
                try:
                    result = await client.remote_request_17cyplus(vin, command)
                except Exception as e:
                    raise HomeAssistantError(
                        f"Command {command!r} rejected: {e}"
                    ) from e
                # The gateway returns failures inside 200 responses as well as
                # by status code, so "no exception" is not the same as "the
                # vehicle acted on it". Log what came back, truncated, so a
                # refusal is distinguishable from a success.
                _LOGGER.warning(
                    "Raw command %r accepted with response: %s",
                    command,
                    str(result)[:500],
                )
                return

        raise HomeAssistantError("No loaded config entry for that vehicle")

    hass.services.async_register(DOMAIN, ENGINE_START, async_service_handle)
    hass.services.async_register(DOMAIN, ENGINE_STOP, async_service_handle)
    hass.services.async_register(DOMAIN, HAZARDS_ON, async_service_handle)
    hass.services.async_register(DOMAIN, HAZARDS_OFF, async_service_handle)
    hass.services.async_register(DOMAIN, DOOR_LOCK, async_service_handle)
    hass.services.async_register(DOMAIN, DOOR_UNLOCK, async_service_handle)
    hass.services.async_register(DOMAIN, REFRESH, async_service_handle)
    hass.services.async_register(DOMAIN, POLL_VEHICLE, async_service_handle)
    hass.services.async_register(DOMAIN, SEND_COMMAND, async_send_command)

    return True

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})

    # Entries created before brand support existed have no BRAND key; they are
    # Toyota, and get_brand defaults accordingly.
    brand = get_brand(entry.data.get(BRAND))

    client = OneClient(
        OneAuth(
            brand=brand,
            initial_tokens=entry.data["tokens"],
            callback=lambda tokens: update_tokens(tokens, hass, entry),
        )
    )
    try:
        await client.auth.check_tokens()
    except AuthError as e:
        _LOGGER.debug("Stored tokens rejected for %s: %s", brand.name, e)
        raise ConfigEntryAuthFailed(e) from e
    except TokenRefreshError as e:
        # The credentials are fine, the token endpoint is not. Retry rather than
        # sending the user through a one-time-code login over a server blip.
        raise ConfigEntryNotReady(e) from e

    coordinator = ToyotaCoordinator(
        hass,
        _LOGGER,
        # Passed explicitly rather than left to the ContextVar fallback, which
        # is also what makes Home Assistant's own "Enable polling for updates"
        # system option apply to this coordinator.
        config_entry=entry,
        name=DOMAIN,
        update_method=lambda: update_vehicles_status(hass, client, entry),
        # None is a supported value meaning never: the coordinator simply does
        # not schedule itself, and manual refreshes still work.
        update_interval=fetch_interval(entry),
    )
    # Entities read this for the device-registry manufacturer. Attached here
    # rather than passed through every platform's entity constructor, which
    # would mean touching all four platforms for one string.
    coordinator.brand = brand

    await coordinator.async_config_entry_first_refresh()

    # Start WebSocket handler for vehicle status push notifications (21MM+)
    ws_handler = ToyotaWebSocketHandler(client)
    vins = [v.vin for v in coordinator.data if v.subscribed] if coordinator.data else []
    if vins:
        await ws_handler.start(vins)
    client._ws_handler = ws_handler

    hass.data[DOMAIN][entry.entry_id] = {
        "toyota_na_client": client,
        "coordinator": coordinator,
        "ws_handler": ws_handler,
    }

    # The vehicle poll runs on its own timer rather than inside the fetch, so
    # the two can be set independently - the point of the whole arrangement is
    # that you can read the cloud often while rarely or never waking the car.
    # Nothing is scheduled at all when the interval is set to never.
    if (poll := poll_interval(entry)) is not None:
        # Must be an async def, not a lambda returning the coroutine. Home
        # Assistant inspects the callable to decide how to run it, and a lambda
        # is not a coroutine function however it is written - so it gets
        # classified as an executor job, run in a worker thread, and the
        # coroutine it returns is dropped without ever being awaited. The timer
        # fires on schedule and the vehicle is silently never polled.
        async def _scheduled_poll(_now) -> None:
            await async_scheduled_poll(hass, entry)

        entry.async_on_unload(
            async_track_time_interval(
                hass,
                _scheduled_poll,
                poll,
                name=f"{DOMAIN} vehicle poll",
                cancel_on_shutdown=True,
            )
        )

    # Stated once per load, at info, because "what is it actually set to do"
    # otherwise cannot be answered from a log at all - the schedules are silent
    # until something happens, and "nothing happened" looks the same whether an
    # interval is off, misread, or broken.
    fetch = fetch_interval(entry)
    _LOGGER.info(
        "Refreshing from %s %s; polling the vehicle %s",
        brand.name,
        f"every {fetch}" if fetch else "only on request",
        f"every {poll}" if poll else "only on request",
    )

    # Home Assistant's own "Enable polling for updates" switch, under the entry's
    # system options, silently overrides the refresh interval and reports
    # nothing anywhere. Worth a warning: it is a second, better-hidden off
    # switch, and someone who set an interval here has clearly not chosen it.
    if fetch is not None and entry.pref_disable_polling:
        _LOGGER.warning(
            "Refreshing is set to every %s, but Home Assistant's own "
            "\"Enable polling for updates\" option is off for this entry, so no "
            "scheduled refresh will happen. Turn it on under the entry's "
            "three-dot menu, System options.",
            fetch,
        )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


def update_tokens(tokens: dict[str, str], hass: HomeAssistant, entry: ConfigEntry):
    _LOGGER.info("Tokens refreshed, updating ConfigEntry")
    data = dict(entry.data)
    data["tokens"] = tokens
    hass.config_entries.async_update_entry(entry, data=data)


async def async_scheduled_poll(hass: HomeAssistant, entry: ConfigEntry):
    """Poll whichever vehicles have gone longer than the interval unpolled.

    The interval is a staleness floor rather than a metronome, so a vehicle a
    button press or automation already woke is left alone until it goes stale
    again. Judged per vehicle, because on a multi-car account one car being
    polled says nothing about another.
    """
    coordinator = (hass.data[DOMAIN].get(entry.entry_id) or {}).get("coordinator")
    poll = poll_interval(entry)
    if coordinator is None or coordinator.data is None or poll is None:
        return

    due = [v for v in coordinator.data if v.subscribed and poll_due(entry, v.vin, poll)]
    if not due:
        # Either something polled recently, or Home Assistant restarted and
        # re-armed the timer before anything was actually due. Either way,
        # waking now would buy nothing.
        _LOGGER.debug("Skipping scheduled poll; nothing is stale enough yet")
        return

    for vehicle in due:
        _LOGGER.info(
            "Polling %s %s for fresh state",
            vehicle.model_year,
            vehicle.model_name,
        )
    # Nothing started this poll, so it names itself as the cause.
    await async_poll_now(hass, entry, coordinator, due, scheduled=True)


async def update_vehicles_status(hass: HomeAssistant, client: OneClient, entry: ConfigEntry):
    """Re-read state the cloud already holds. Never contacts the vehicle."""
    try:
        _LOGGER.debug("Updating vehicle status")
        raw_vehicles = await get_vehicles(client)
        if not raw_vehicles:
            # These are undocumented, reverse-engineered endpoints on a service
            # that changes without notice. An empty list usually means a new
            # required header or a stale session, not a vanished car - so leave
            # the entry loaded and try again next interval rather than failing
            # setup and forcing the user to reconfigure.
            _LOGGER.warning(
                "%s returned no vehicles. If this persists, the backend may have "
                "changed; run scripts/validate_brand.py to diagnose.",
                client.brand.name,
            )
            return []
        vehicles: list[ToyotaVehicle] = []
        for vehicle in raw_vehicles:
            if vehicle.subscribed is not True:
                _LOGGER.warning(
                    f"Your {vehicle.model_year} {vehicle.model_name} needs a remote services subscription to fully work with Home Assistant."
                )
            vehicles.append(vehicle)
        return vehicles
    except AuthError as e:
        # Hand off to Home Assistant's reauth flow rather than retrying the
        # stored password on a loop. Login now needs an OTP the integration
        # cannot supply unattended, and repeatedly replaying bad credentials
        # risks the account being locked.
        _LOGGER.debug("Authentication failed, requesting reauth: %s", e)
        raise ConfigEntryAuthFailed(e) from e
    except Exception as e:
        if is_connection_error(e):
            # A home internet drop or DNS failure, not a fault here: one line,
            # with the traceback only at debug. The coordinator retries within
            # minutes (see coordinator.CONNECTION_RETRY_SECONDS).
            _LOGGER.warning(
                "Couldn't reach the %s servers: %s. Retrying shortly.",
                client.brand.name,
                e,
            )
            _LOGGER.debug("Connection failure detail", exc_info=True)
            # Home Assistant logs this one at info, so the line above is the
            # only one the outage puts in the log at the default level.
            raise UpdateFailedUnreachable(e) from e
        _LOGGER.exception("Error fetching data")
        raise UpdateFailed(e) from e


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Unload a config entry."""
    # Stop WebSocket handler
    entry_data = hass.data[DOMAIN].get(entry.entry_id, {})
    ws_handler = entry_data.get("ws_handler")
    if ws_handler:
        await ws_handler.stop()

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok
