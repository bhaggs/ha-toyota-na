"""Run the integration for real against Home Assistant and check what it does.

Deliberately not an import check. A name referenced inside a function body does
not fail at import, which is how a NameError once reached a release; and a timer
handed a callable Home Assistant never awaits still "registers" fine, which is
how a dead scheduled poll once did. So this runs async_setup, every platform's
async_setup_entry and the timers, and asserts on behaviour.

Requires Python 3.14.2 or later (Home Assistant's own floor), and:

    pip install "homeassistant==2026.12.3" "toyota-na==2.1.1" \\
        SQLAlchemy fnv-hash-fast psutil-home-assistant

The last three are the recorder's requirements, needed for the end-to-end
Activity details check. Run from the repository root:

    python scripts/verify_integration.py

Nothing is written to the repository; everything lives in a temp directory.
Exits non-zero if any check fails.
"""
import asyncio
import logging
import sys
import tempfile
import time
import traceback
import types
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from homeassistant import loader  # noqa: E402
from homeassistant.config_entries import (  # noqa: E402
    ConfigEntries,
    ConfigEntryState,
    OptionsFlowWithReload,
)
from homeassistant.core import (  # noqa: E402
    Context,
    HassJobType,
    HomeAssistant,
    callback,
    get_hassjob_callable_job_type,
)
from homeassistant.helpers import (  # noqa: E402
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError  # noqa: E402
from homeassistant.helpers import update_coordinator  # noqa: E402
from homeassistant.helpers.update_coordinator import CoordinatorEntity  # noqa: E402
import homeassistant.util.dt as dt_util  # noqa: E402

import custom_components.toyota_na as pkg  # noqa: E402
from custom_components.toyota_na import (  # noqa: E402
    PLATFORMS,
    async_scheduled_poll,
    async_setup,
    async_setup_entry,
    config_flow,
    coordinator as coord_mod,
    logbook as toyota_logbook,
)
from custom_components.toyota_na.base_entity import ToyotaNABaseEntity  # noqa: E402
from custom_components.toyota_na.const import (  # noqa: E402
    DOMAIN,
    EVENT_VEHICLE_POLLED,
    EVENT_VEHICLE_REPORT,
)
from custom_components.toyota_na.coordinator import (  # noqa: E402
    CAUSE_TTL_SECONDS,
    ToyotaCoordinator,
    async_fire_cause,
)
from custom_components.toyota_na.oneapi import get_brand  # noqa: E402
from custom_components.toyota_na.patch_base_vehicle import (  # noqa: E402
    ApiVehicleGeneration,
    VehicleFeatures,
)
from custom_components.toyota_na.polling import (  # noqa: E402
    LEGACY_POLLED_AT,
    POLLED_AT,
    async_poll_now,
    fetch_interval,
    poll_due,
    poll_interval,
)

FAILED: list[str] = []
TMP = tempfile.mkdtemp(prefix="toyota_na_verify_")
REAL_SLEEP = asyncio.sleep
LOG = logging.getLogger("verify")


def check(label: str, cond: bool, extra: str = "") -> None:
    print(("  PASS  " if cond else "  FAIL  ") + label + (f"   {extra}" if extra else ""))
    if not cond:
        FAILED.append(label)


def fast_sleep():
    """Skip REFRESH_SETTLE_SECONDS. Captured first, or the patch recurses."""
    return patch(
        "custom_components.toyota_na.polling.asyncio.sleep",
        new=lambda _seconds: REAL_SLEEP(0),
    )


def fake_device_registry():
    """A device registry that knows every vehicle, as device-abc."""
    # Deliberately no async_get_device: it is deprecated from 2026.9, so a call
    # to it creeping back in should fail here rather than pass quietly.
    device = types.SimpleNamespace(id="device-abc")
    registry = types.SimpleNamespace(
        async_get_device_by_identifier=lambda identifier, config_entry_id: device,
    )
    return patch.object(coord_mod.dr, "async_get", return_value=registry)


async def _noop(*_args, **_kwargs):
    return None


def collect(append):
    """An event listener that appends each event.

    Must be a real @callback function. A plain lambda gets classified as an
    executor job, and the decorator cannot mark a builtin like list.append.
    """

    @callback
    def _on_event(event):
        append(event)

    return _on_event


# --------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------


def _all_features(report_time: float):
    """Every feature the entity tables reference, with a plausible reading.

    The platforms filter on the vehicle entity type, so a stub with an empty
    features dict silently produces zero entities - which looks like a pass if
    you only assert "no exception".
    """
    from toyota_na.vehicle.entity_types.ToyotaLocation import ToyotaLocation
    from toyota_na.vehicle.entity_types.ToyotaLockableOpening import (
        ToyotaLockableOpening,
    )
    from toyota_na.vehicle.entity_types.ToyotaNumeric import ToyotaNumeric
    from toyota_na.vehicle.entity_types.ToyotaRemoteStart import ToyotaRemoteStart

    from custom_components.toyota_na import const, device_tracker

    features = {}
    for row in const.BINARY_SENSORS:
        features[row["feature"]] = ToyotaLockableOpening(closed=True, locked=True)
    for row in const.SENSORS:
        features[row["feature"]] = ToyotaNumeric(42, "km")
    for row in device_tracker.features_sensors:
        features[row["feature"]] = ToyotaLocation(37.5, -122.3)
    features[VehicleFeatures.RemoteStartStatus] = ToyotaRemoteStart(None, False, 0)
    features[VehicleFeatures.LastTimeStamp] = ToyotaNumeric(report_time, "")
    return features


class FakeVehicle:
    def __init__(self, vin, subscribed=True, report_time=None):
        self.vin = vin
        self.subscribed = subscribed
        self.model_name = "Solterra"
        self.model_year = "2024"
        self.electric = True
        self.generation = ApiVehicleGeneration.MM24
        self.capabilities = {"trunkLockUnlockCapable": True}
        self.health_details = {}
        self.polled = 0
        self.sent = []
        self.features = _all_features(
            report_time if report_time is not None else time.time() - 7200
        )

    def report(self, when: float) -> None:
        """Change the report time in place, as a real poll's parse does."""
        from toyota_na.vehicle.entity_types.ToyotaNumeric import ToyotaNumeric

        self.features[VehicleFeatures.LastTimeStamp] = ToyotaNumeric(when, "")

    async def poll_vehicle_refresh(self):
        self.polled += 1
        return True

    async def send_command(self, command):
        self.sent.append(command)


def fake_entry(entry_id="e1", data=None, options=None, disable_polling=False):
    entry = types.SimpleNamespace(
        entry_id=entry_id,
        data=data if data is not None else {},
        options=options if options is not None else {},
        title="Subaru",
        update_listeners=[],
        pref_disable_polling=disable_polling,
        state=ConfigEntryState.SETUP_IN_PROGRESS,
    )
    entry.unloads = []
    entry.async_on_unload = entry.unloads.append
    return entry


def stub_config_entries(hass):
    def update(entry, data=None, **_):
        if data is not None:
            entry.data = data
        return True

    hass.config_entries = types.SimpleNamespace(
        async_update_entry=update, async_forward_entry_setups=_noop
    )


def make_coordinator(hass, entry, vehicles):
    coordinator = ToyotaCoordinator(
        hass,
        LOG,
        config_entry=entry,
        name=DOMAIN,
        update_method=None,
        update_interval=None,
    )
    coordinator.data = vehicles
    coordinator.brand = get_brand("S")
    return coordinator


HASSES: list[HomeAssistant] = []


def new_hass() -> HomeAssistant:
    hass = HomeAssistant(tempfile.mkdtemp(dir=TMP))
    hass.config.skip_pip = True
    HASSES.append(hass)
    return hass


# --------------------------------------------------------------------------
# Sections
# --------------------------------------------------------------------------


async def s1_setup_and_services():
    hass = new_hass()
    check("async_setup returned True", await async_setup(hass, {}) is True)
    for service in ("refresh", "poll_vehicle", "engine_start", "send_command"):
        check(
            f"service {DOMAIN}.{service} registered",
            hass.services.has_service(DOMAIN, service),
        )
    check(
        "options flow is a real OptionsFlowWithReload",
        issubclass(config_flow.ToyotaNAOptionsFlow, OptionsFlowWithReload),
    )
    check(
        "async_get_options_flow is wired up",
        callable(config_flow.ToyotaNAConfigFlow.async_get_options_flow),
    )
    check(
        "logbook platform describes events",
        callable(getattr(toyota_logbook, "async_describe_events", None)),
    )


async def s2_interval_matrix():
    cases = [
        ({}, timedelta(minutes=10), timedelta(hours=2), "defaults match the old hardcoded values"),
        ({"fetch_interval": 5, "poll_interval": 24}, timedelta(minutes=5), timedelta(hours=24), "explicit"),
        ({"fetch_interval": 0, "poll_interval": 0}, None, None, "0 means never"),
        ({"fetch_interval": "x", "poll_interval": None}, timedelta(minutes=10), timedelta(hours=2), "junk falls back"),
    ]
    logging.getLogger("custom_components.toyota_na.polling").setLevel(logging.ERROR)
    for options, want_fetch, want_poll, label in cases:
        entry = types.SimpleNamespace(options=options)
        check(f"fetch {label}", fetch_interval(entry) == want_fetch, str(fetch_interval(entry)))
        check(f"poll  {label}", poll_interval(entry) == want_poll, str(poll_interval(entry)))


async def s3_platforms():
    hass = new_hass()
    vehicles = [
        FakeVehicle("JF2ZCACC1R8000001"),
        FakeVehicle("JF2ZCACC1R8000002", subscribed=False),
    ]
    entry = fake_entry()
    coordinator = make_coordinator(hass, entry, vehicles)
    hass.data[DOMAIN] = {"e1": {"coordinator": coordinator}}

    counts = {}
    for platform in PLATFORMS:
        module = __import__(f"custom_components.toyota_na.{platform}", fromlist=["x"])
        added = []
        await module.async_setup_entry(
            hass, entry, lambda entities, *a, **k: added.extend(entities)
        )
        counts[platform] = len(added)
    print("   " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    check("every platform produced entities", all(counts.values()), str(counts))


async def s4_buttons():
    hass = new_hass()
    vehicles = [
        FakeVehicle("JF2ZCACC1R8000001"),
        FakeVehicle("JF2ZCACC1R8000002", subscribed=False),
    ]
    entry = fake_entry()
    coordinator = make_coordinator(hass, entry, vehicles)
    hass.data[DOMAIN] = {"e1": {"coordinator": coordinator}}
    from custom_components.toyota_na import button

    buttons = []
    await button.async_setup_entry(hass, entry, lambda e, *a, **k: buttons.extend(e))
    ids = [b.unique_id for b in buttons]
    names = {b.unique_id: b._attr_name for b in buttons}
    check("unique_ids are unique", len(ids) == len(set(ids)), str(len(ids)))
    check("refresh key preserved", "JF2ZCACC1R8000001-refresh" in ids)
    check(
        "poll_vehicle only on the subscribed vehicle",
        "JF2ZCACC1R8000001-poll_vehicle" in ids
        and "JF2ZCACC1R8000002-poll_vehicle" not in ids,
    )
    check("Refresh offered to the unsubscribed vehicle", "JF2ZCACC1R8000002-refresh" in ids)
    check(
        "names are Refresh / Poll vehicle",
        names["JF2ZCACC1R8000001-refresh"] == "Refresh"
        and names["JF2ZCACC1R8000001-poll_vehicle"] == "Poll vehicle",
    )

    print("   -- Refresh press --")
    refresh = next(b for b in buttons if b.unique_id == "JF2ZCACC1R8000001-refresh")
    requested = []

    async def record_refresh():
        requested.append(1)

    coordinator.async_request_refresh = record_refresh
    press = Context(user_id="user-1")
    refresh.async_set_context(press)
    await refresh.async_press()
    check("Refresh wakes no vehicle", sum(v.polled for v in vehicles) == 0)
    check("Refresh requests a cloud fetch", requested == [1])
    check(
        "Refresh holds the press as the pending cause",
        coordinator.pending_causes.get("JF2ZCACC1R8000001", (None,))[0] is press,
    )


async def s5_scheduled_poll_guard():
    hass = new_hass()
    stub_config_entries(hass)
    vehicles = [FakeVehicle("VIN0000000000001"), FakeVehicle("VIN0000000000002", subscribed=False)]
    entry = fake_entry(options={"poll_interval": 2})
    coordinator = make_coordinator(hass, entry, vehicles)
    coordinator.async_request_refresh = _noop
    hass.data[DOMAIN] = {"e1": {"coordinator": coordinator}}

    with fast_sleep(), fake_device_registry():
        await async_scheduled_poll(hass, entry)
        check("subscribed vehicle polled once", vehicles[0].polled == 1)
        check("unsubscribed vehicle skipped", vehicles[1].polled == 0)
        recorded = entry.data.get(POLLED_AT) or {}
        check("poll recorded per-VIN", vehicles[0].vin in recorded, str(recorded))
        check("unsubscribed vehicle not recorded", vehicles[1].vin not in recorded)
        await async_scheduled_poll(hass, entry)
        check("immediate second poll is skipped", vehicles[0].polled == 1)
        entry.data = {POLLED_AT: {v: t - 2 * 3600 for v, t in recorded.items()}}
        await async_scheduled_poll(hass, entry)
        check("poll happens once actually due", vehicles[0].polled == 2)

    never = fake_entry(options={"poll_interval": 0})
    vehicles[0].polled = 0
    await async_scheduled_poll(hass, never)
    check("poll interval 0 never polls", vehicles[0].polled == 0)


async def _run_setup(hass, options, disable_polling=False):
    tracked, actions = [], []
    entry = fake_entry(
        entry_id="e9",
        data={"brand": "S", "tokens": {}},
        options=options,
        disable_polling=disable_polling,
    )
    vehicles = [FakeVehicle("JF2ZCACC1R8000009")]
    stub_config_entries(hass)
    hass.data.setdefault(DOMAIN, {})

    def spy(_hass, action, interval, **_kw):
        tracked.append(interval)
        actions.append(action)
        return lambda: None

    async def fake_get_vehicles(_client):
        return vehicles

    with patch.object(pkg, "async_track_time_interval", spy), patch.object(
        pkg, "get_vehicles", fake_get_vehicles
    ), patch.object(pkg.OneAuth, "check_tokens", _noop), patch.object(
        pkg.ToyotaWebSocketHandler, "start", _noop
    ):
        ok = await async_setup_entry(hass, entry)
    return ok, tracked, actions, entry, vehicles


async def s6_setup_entry_wiring():
    hass = new_hass()
    fired = []
    for event_type in (EVENT_VEHICLE_POLLED, EVENT_VEHICLE_REPORT):
        hass.bus.async_listen(event_type, collect(fired.append))

    ok, tracked, _, entry_on, _ = await _run_setup(hass, {"poll_interval": 3})
    coordinator = hass.data[DOMAIN]["e9"]["coordinator"]
    await hass.async_block_till_done()
    check("async_setup_entry returned True", ok is True)
    check("coordinator is a ToyotaCoordinator", isinstance(coordinator, ToyotaCoordinator))
    check("poll timer at the configured interval", tracked == [timedelta(hours=3)], str(tracked))
    check("coordinator got the config entry", coordinator.config_entry is entry_on)
    check("fetch interval applied", coordinator.update_interval == timedelta(minutes=10))
    check("loading the integration fires no cause event", fired == [], str(fired))

    _, tracked_off, _, entry_off, _ = await _run_setup(hass, {"poll_interval": 0, "fetch_interval": 0})
    check("poll 0 schedules no timer", tracked_off == [])
    check(
        "fetch 0 leaves the coordinator unscheduled",
        hass.data[DOMAIN]["e9"]["coordinator"].update_interval is None,
    )
    check(
        "timer registered for cleanup on unload",
        len(entry_on.unloads) - len(entry_off.unloads) == 1,
        f"with={len(entry_on.unloads)} without={len(entry_off.unloads)}",
    )
    check("entry has no update listeners", entry_on.update_listeners == [])

    print("   -- the timer callable is one HA will actually await --")
    _, _, actions, _, vehicles = await _run_setup(hass, {"poll_interval": 3})
    action = actions[0]
    check(
        "poll callable is a coroutine function, not a lambda",
        get_hassjob_callable_job_type(action) is HassJobType.Coroutinefunction,
    )
    hass.data[DOMAIN]["e9"]["coordinator"].async_request_refresh = _noop
    with fast_sleep(), fake_device_registry():
        await action(None)
    check("invoking it polls the vehicle", vehicles[0].polled == 1, f"polled={vehicles[0].polled}")

    print("   -- setup states the schedule, and flags HA's polling override --")

    class Capture(logging.Handler):
        def __init__(self):
            super().__init__()
            self.records = []

        def emit(self, record):
            self.records.append((record.levelname, record.getMessage()))

    capture = Capture()
    package_log = logging.getLogger("custom_components.toyota_na")
    package_log.addHandler(capture)
    package_log.setLevel(logging.DEBUG)
    try:
        await _run_setup(hass, {"fetch_interval": 10, "poll_interval": 3})
        check(
            "logs the configured schedule",
            any("every 0:10:00" in m and "every 3:00:00" in m for _, m in capture.records),
        )
        capture.records.clear()
        await _run_setup(hass, {"fetch_interval": 0, "poll_interval": 0})
        check("says 'only on request' when both are off", any("only on request" in m for _, m in capture.records))
        capture.records.clear()
        await _run_setup(hass, {"fetch_interval": 10}, disable_polling=True)
        check(
            "warns when HA's own polling toggle is off",
            any(level == "WARNING" and "Enable polling for updates" in m for level, m in capture.records),
        )
    finally:
        package_log.removeHandler(capture)


async def s7_staleness_floor():
    hass = new_hass()
    stub_config_entries(hass)
    a, b = FakeVehicle("VINAAAAAAAAAAAAA"), FakeVehicle("VINBBBBBBBBBBBBB")
    entry = fake_entry(options={"poll_interval": 2})
    coordinator = make_coordinator(hass, entry, [a, b])
    coordinator.async_request_refresh = _noop
    hass.data[DOMAIN] = {"e1": {"coordinator": coordinator}}

    with fast_sleep(), fake_device_registry():
        await async_poll_now(hass, entry, coordinator, [a], context=Context())
        check("manual poll wakes A", a.polled == 1)
        check("manual poll defers A's schedule", not poll_due(entry, a.vin, timedelta(hours=2)))
        check("...but not B's", poll_due(entry, b.vin, timedelta(hours=2)))
        a.polled = b.polled = 0
        await async_scheduled_poll(hass, entry)
        check("scheduled poll skips the just-polled car", a.polled == 0)
        check("scheduled poll still wakes the stale one", b.polled == 1)

        c = FakeVehicle("VINCCCCCCCCCCCCC")

        async def unreachable():
            raise RuntimeError("telematics unreachable")

        c.poll_vehicle_refresh = unreachable
        logging.getLogger("custom_components.toyota_na.polling").setLevel(logging.ERROR)
        check("failed wake returns False", await async_poll_now(hass, entry, coordinator, [c]) is False)
        check("failed wake records nothing", poll_due(entry, c.vin, timedelta(hours=2)))
        check("failed wake registers no cause", c.vin not in coordinator.pending_causes)

    legacy = fake_entry(data={LEGACY_POLLED_AT: time.time()})
    check("legacy entry-wide timestamp still defers", not poll_due(legacy, a.vin, timedelta(hours=2)))
    stale = fake_entry(data={LEGACY_POLLED_AT: time.time() - 3 * 3600})
    check("legacy timestamp older than the interval is due", poll_due(stale, a.vin, timedelta(hours=2)))


async def s8_cause_routing():
    hass = new_hass()
    stub_config_entries(hass)
    base = time.time() - 7200
    a = FakeVehicle("VINAAAAAAAAAAAAA", report_time=base)
    b = FakeVehicle("VINBBBBBBBBBBBBB", report_time=base)
    entry = fake_entry()
    coordinator = make_coordinator(hass, entry, None)

    async def fetch():
        return [a, b]

    coordinator.update_method = fetch
    dispatches: list[dict] = []
    coordinator.async_add_listener(lambda: dispatches.append(dict(coordinator.update_contexts)))
    polled_events, report_events = [], []
    hass.bus.async_listen(EVENT_VEHICLE_POLLED, collect(polled_events.append))
    hass.bus.async_listen(EVENT_VEHICLE_REPORT, collect(report_events.append))

    async def refresh():
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        return dispatches[-1]

    with fast_sleep(), fake_device_registry():
        contexts = await refresh()
        check("first refresh fires nothing", not polled_events and not report_events)
        check("first refresh applies no context", contexts == {})

        contexts = await refresh()
        check("unchanged report fires nothing", not report_events)
        check("unchanged report applies no context", contexts == {})

        print("   -- scheduled poll --")
        coordinator.async_request_refresh = _noop
        await async_poll_now(hass, entry, coordinator, [a], scheduled=True)
        await hass.async_block_till_done()
        check("scheduled poll fires one polled event", len(polled_events) == 1)
        event = polled_events[0]
        check("event data is the device id only", dict(event.data) == {"device_id": "device-abc"}, str(event.data))
        check("no VIN anywhere in the event data", a.vin not in repr(event.data))
        check(
            "the immediate dispatch carries the poll's context",
            dispatches[-1].get(a.vin) is event.context,
        )
        check("...for that vehicle only", b.vin not in dispatches[-1])
        check("update_contexts emptied after dispatch", coordinator.update_contexts == {})
        coordinator.async_set_updated_data([a, b])
        check("a second dispatch reapplies nothing", dispatches[-1] == {})

        contexts = await refresh()
        check("an early refresh with no new report leaves the cause pending", a.vin in coordinator.pending_causes)
        check("...and fires no report event", not report_events)

        a.report(time.time())
        contexts = await refresh()
        check("the refresh that brings the report credits the poll", contexts.get(a.vin) is event.context)
        check("...and consumes the pending cause", a.vin not in coordinator.pending_causes)
        check("...without a report event", not report_events)

        print("   -- button or service press --")
        press = Context(user_id="user-1")
        await async_poll_now(hass, entry, coordinator, [a], context=press)
        await hass.async_block_till_done()
        check("a press fires no polled event of our own", len(polled_events) == 1)
        check("the immediate dispatch carries the press", dispatches[-1].get(a.vin) is press)
        a.report(time.time() + 1)
        contexts = await refresh()
        check("the report is credited to the press, not the settle-expired entity", contexts.get(a.vin) is press)

        print("   -- the vehicle reports on its own --")
        b.report(time.time())
        contexts = await refresh()
        check("a report event fires for B", len(report_events) == 1)
        check("B's update carries that event's context", contexts.get(b.vin) is report_events[0].context)
        check("A is untouched", a.vin not in contexts)

        print("   -- windows and clocks --")
        stale = Context(user_id="user-2")
        coordinator.pending_causes[a.vin] = (stale, time.time() - CAUSE_TTL_SECONDS - 1)
        a.report(time.time() + 2)
        contexts = await refresh()
        check("a cause past its window is not credited", contexts.get(a.vin) is not stale)
        check("...a report event is used instead", contexts.get(a.vin) is report_events[-1].context)

        later = Context(user_id="user-3")
        coordinator.async_set_cause([a.vin], later)
        a.report(a.features[VehicleFeatures.LastTimeStamp].value + 1)  # still newer than last seen...
        a.report(time.time() - 3600)  # ...but made an hour before the cause was set
        coordinator._report_times[a.vin] = time.time() - 3601
        contexts = await refresh()
        check("a report older than the cause is not credited to it", contexts.get(a.vin) is not later)
        check("...and the cause keeps waiting for its own report", coordinator.pending_causes.get(a.vin, (None,))[0] is later)

    print("   -- the entity applies it at write time --")
    entity = ToyotaNABaseEntity(coordinator, "last_updated", "Last updated", a.vin)
    other = ToyotaNABaseEntity(coordinator, "last_updated", "Last updated", b.vin)
    seen = []
    entity.async_set_context = seen.append
    other.async_set_context = seen.append
    marker = Context()
    coordinator.update_contexts = {a.vin: marker}
    with patch.object(CoordinatorEntity, "_handle_coordinator_update", lambda self: None):
        entity._handle_coordinator_update()
        other._handle_coordinator_update()
    check("the matching vehicle's entity sets the context", seen == [marker], str(seen))


async def actions_through_the_registry(hass, vin):
    """Run the integration's actions against a real device registry entry.

    Called while frame reports are being captured, so a deprecated device
    property read by a handler fails the check there.
    """
    entry = types.SimpleNamespace(
        entry_id="entry-actions", domain=DOMAIN, title="Subaru", subentries={},
        disabled_by=None, pref_disable_new_entities=False,
    )
    with patch.object(hass.config_entries, "async_get_entry", return_value=entry):
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, vin)}, name="Solterra"
        )
    vehicle = FakeVehicle(vin)
    refreshes, raw = [], []

    async def request_refresh():
        refreshes.append(True)

    async def remote_request(command_vin, command):
        raw.append((command_vin, command))

    coordinator = types.SimpleNamespace(
        data=[vehicle], async_set_cause=lambda *_: None, async_request_refresh=request_refresh
    )
    await async_setup(hass, {})

    async def act(action, **data):
        await hass.services.async_call(
            DOMAIN, action, {"vehicle": device.id, **data}, blocking=True
        )

    # Nothing loaded for the entry yet: refused, not a crash.
    await act("refresh")
    try:
        await act("send_command", command="buzzer-warning")
        refused = False
    except HomeAssistantError:
        refused = True
    check("actions for an entry that isn't loaded do nothing", not refreshes and not raw and refused)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "coordinator": coordinator,
        "toyota_na_client": types.SimpleNamespace(remote_request_17cyplus=remote_request),
    }
    await act("refresh")
    check("the refresh action refreshes", len(refreshes) == 1)
    await act("door_lock")
    check("the door_lock action reaches the vehicle", len(vehicle.sent) == 1, str(vehicle.sent))
    await act("send_command", command="buzzer-warning")
    check("the send_command action reaches the vehicle", raw == [(vin, "buzzer-warning")], str(raw))


async def s9_logbook_end_to_end():
    """The contract Activity details actually reads: context_* on a logbook row."""
    from homeassistant.components.logbook import _process_logbook_platform
    from homeassistant.components.logbook.helpers import async_determine_event_types
    from homeassistant.components.logbook.models import LogbookConfig
    from homeassistant.components.logbook.processor import EventProcessor
    from homeassistant.helpers.recorder import get_instance
    from homeassistant.setup import async_setup_component

    hass = new_hass()
    # As bootstrap.py does. Without the frame helper, a deprecated Home Assistant
    # API called from the integration raises here instead of being reported the
    # way a real install reports it.
    from homeassistant.helpers import frame

    frame.async_setup(hass)
    loader.async_setup(hass)
    hass.config_entries = ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    # The same bring-up bootstrap.py performs: the device registry is set up
    # first, then every registry loads, since they reference one another.
    from homeassistant.helpers import (
        area_registry,
        category_registry,
        floor_registry,
        issue_registry,
        label_registry,
    )

    dr.async_setup(hass)
    await asyncio.gather(
        area_registry.async_load(hass, load_empty=True),
        category_registry.async_load(hass, load_empty=True),
        dr.async_load(hass, load_empty=True),
        er.async_load(hass, load_empty=True),
        floor_registry.async_load(hass, load_empty=True),
        issue_registry.async_load(hass, load_empty=True),
        label_registry.async_load(hass, load_empty=True),
    )
    # bootstrap.py does this before any component is set up; the recorder reads
    # the data it creates while constructing itself.
    from homeassistant.helpers.recorder import async_initialize_recorder

    async_initialize_recorder(hass)
    database = Path(hass.config.config_dir) / "verify.db"
    check(
        "recorder set up on SQLite",
        await async_setup_component(
            hass, "recorder", {"recorder": {"db_url": f"sqlite:///{database}", "commit_interval": 0}}
        ),
    )
    await hass.async_start()
    recorder = get_instance(hass)
    await recorder.async_block_till_done()

    hass.data["logbook"] = LogbookConfig({})
    _process_logbook_platform(hass, DOMAIN, toyota_logbook)

    entity_id = "sensor.solterra_last_updated"
    vin = "JF2ZCACC1R8000001"
    start = dt_util.utcnow() - timedelta(minutes=5)

    # A deprecated Home Assistant API called from the integration is reported by
    # the frame helper as a warning naming it. The unit sections patch the device
    # registry out, so this is the only place such a call can surface.
    class FrameReports(logging.Handler):
        def __init__(self):
            super().__init__(logging.WARNING)
            self.messages = []

        def emit(self, record):
            self.messages.append(record.getMessage())

    reports = FrameReports()
    frame_log = logging.getLogger("homeassistant.helpers.frame")
    frame_log.addHandler(reports)
    async def caused_by(event_type):
        """Fire a cause event, then let the clock move on before the state write.

        The logbook orders rows by timestamp and treats the first row it reads
        for a context as that context's origin. Firing and writing on adjacent
        lines can land both in the same microsecond, and the database may then
        return the state row first, losing the cause: an occasional flake. In
        the integration the coordinator's dispatch runs between the two, so the
        event comes first; this keeps the test to that order.
        """
        context = async_fire_cause(hass, "entry-e2e", event_type, vin)
        fired_by = time.time()
        while time.time() == fired_by:
            await asyncio.sleep(0)
        return context

    try:
        hass.states.async_set(entity_id, "initial")
        hass.states.async_set(entity_id, "polled", context=await caused_by(EVENT_VEHICLE_POLLED))
        hass.states.async_set(entity_id, "reported", context=await caused_by(EVENT_VEHICLE_REPORT))
        # A press as Home Assistant actually delivers one: a service call, which
        # records a call_service event under the caller's context. User ids are
        # UUID hex; the recorder silently drops anything else.
        hass.services.async_register("button", "press", _noop)
        press = Context(user_id="1f2e3d4c5b6a79881f2e3d4c5b6a7988")
        await hass.services.async_call("button", "press", {}, blocking=True, context=press)
        hass.states.async_set(entity_id, "pressed", context=press)
        hass.states.async_set(entity_id, "uncaused")
        await hass.async_block_till_done()
        await actions_through_the_registry(hass, vin)
        await recorder.async_block_till_done()
    finally:
        frame_log.removeHandler(reports)
    ours = [message for message in reports.messages if DOMAIN in message]
    check("no deprecated Home Assistant API reported against the integration", not ours, str(ours))

    processor = EventProcessor(
        hass, async_determine_event_types(hass, [entity_id], None), [entity_id], None, None, False, True
    )
    rows = await recorder.async_add_executor_job(
        processor.get_events, start, dt_util.utcnow() + timedelta(minutes=5)
    )
    by_state = {row.get("state"): row for row in rows if row.get("entity_id") == entity_id}

    polled = by_state.get("polled", {})
    check("scheduled poll row: context_name", polled.get("context_name") == "Scheduled poll vehicle", str(polled))
    check("scheduled poll row: context_domain", polled.get("context_domain") == DOMAIN)
    check("scheduled poll row: context_event_type", polled.get("context_event_type") == EVENT_VEHICLE_POLLED)
    reported = by_state.get("reported", {})
    check("vehicle report row: context_name", reported.get("context_name") == "Cloud refresh", str(reported))
    check("vehicle report row: context_domain", reported.get("context_domain") == DOMAIN)
    # What Activity details reads to show "By <person> - Action used: Press".
    pressed = by_state.get("pressed", {})
    check(
        "press row: context_user_id is the person who pressed",
        pressed.get("context_user_id") == press.user_id,
        str(pressed),
    )
    check("press row: context_event_type is the service call", pressed.get("context_event_type") == "call_service")
    check(
        "press row: context_domain and context_service name the press",
        pressed.get("context_domain") == "button" and pressed.get("context_service") == "press",
    )
    uncaused = by_state.get("uncaused", {})
    check(
        "uncaused row carries no cause (the old behaviour)",
        "uncaused" in by_state and not uncaused.get("context_name") and not uncaused.get("context_user_id"),
        str(uncaused),
    )


async def s10_refused_polls():
    """A poll the servers refuse must not be recorded, credited, or reported as done."""
    import json

    import aiohttp
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.toyota_na.button import ToyotaButton
    from custom_components.toyota_na.const import POLL_VEHICLE
    from custom_components.toyota_na.oneapi import OneAuth, client as client_mod
    from custom_components.toyota_na.oneapi.client import GraphQLError, OneClient
    from custom_components.toyota_na.patch_seventeen_cy import SeventeenCYToyotaVehicle
    from custom_components.toyota_na.patch_seventeen_cy_plus import (
        SeventeenCYPlusToyotaVehicle,
    )

    vin = "JF2ZCACC1R8000001"

    def returning(value):
        async def _returns(*_args, **_kwargs):
            return value

        return _returns

    def rest_429():
        return aiohttp.ClientResponseError(
            request_info=types.SimpleNamespace(
                real_url="https://onecdn.telematicsct.com/oneapi/v1/global/remote/refresh-status"
            ),
            history=(),
            status=429,
            message="Too Many Requests",
        )

    def fake_client(graphql=None, rest=None, legacy=None):
        async def outcome(error):
            if error is not None:
                raise error
            return {}

        return types.SimpleNamespace(
            auth=types.SimpleNamespace(get_guid=returning("guid")),
            graphql_pre_wake=_noop,
            graphql_confirm_subscription=_noop,
            graphql_refresh_status=lambda _vin: outcome(graphql),
            send_refresh_request_17cyplus=lambda _vin: outcome(rest),
            send_refresh_status=lambda _vin, _generation: outcome(legacy),
            describe_refusal=OneClient.describe_refusal,
        )

    def vehicle(cls, client):
        built = object.__new__(cls)
        built._client = client
        built._vin = vin
        built._has_electric = False
        built._features = {}
        built._generation = ApiVehicleGeneration.CY17
        return built

    class Warnings(logging.Handler):
        def __init__(self):
            super().__init__(logging.WARNING)
            self.messages = []

        def emit(self, record):
            self.messages.append(record.getMessage())

    warnings = Warnings()
    package_log = logging.getLogger("custom_components.toyota_na")
    package_log.addHandler(warnings)

    async def attempt(built):
        warnings.messages.clear()
        return await built.poll_vehicle_refresh(), list(warnings.messages)

    try:
        plus = SeventeenCYPlusToyotaVehicle
        ok, logged = await attempt(vehicle(plus, fake_client()))
        check("both refreshes accepted: accepted, no warning", ok is True and not logged, str(logged))

        ok, logged = await attempt(vehicle(plus, fake_client(rest=rest_429())))
        check("GraphQL accepted, REST throttled (mmiller7's log): still accepted", ok is True)
        check("...and no warning for a poll that worked", not logged, str(logged))

        ok, logged = await attempt(
            vehicle(plus, fake_client(graphql=GraphQLError("RefreshVehicleStatus", 429, ""), rest=rest_429()))
        )
        check("both throttled: refused", ok is False)
        check("...with one warning naming the rate limit", len(logged) == 1 and "rate-limited" in logged[0], str(logged))
        check("...and the VIN masked to its last four", bool(logged) and vin not in logged[0] and "...0001" in logged[0])

        ok, logged = await attempt(
            vehicle(
                plus,
                fake_client(graphql=GraphQLError("RefreshVehicleStatus", None, "Unauthorized: denied"), rest=rest_429()),
            )
        )
        check("refused for different reasons: refused", ok is False)
        check(
            "...listing both, without claiming a rate limit",
            len(logged) == 1
            and "GraphQL refresh" in logged[0]
            and "REST refresh" in logged[0]
            and "rate-limited" not in logged[0],
            str(logged),
        )

        ok, logged = await attempt(vehicle(SeventeenCYToyotaVehicle, fake_client(legacy=rest_429())))
        check("17CY throttled: refused, with a rate-limit warning", ok is False and len(logged) == 1 and "rate-limited" in logged[0], str(logged))
        ok, logged = await attempt(vehicle(SeventeenCYToyotaVehicle, fake_client()))
        check("17CY accepted: accepted, no warning", ok is True and not logged)
    finally:
        package_log.removeHandler(warnings)

    check(
        "'Device limit exceeded' is not treated as a rate limit",
        not OneClient.is_rate_limited(
            GraphQLError("ConfirmSubscriptionStatus", None, "APPSYNC-429: Device limit exceeded")
        ),
    )

    print("   -- graphql_request refusal modes --")

    def fake_session(status, body):
        class Response:
            async def text(self):
                return body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

        Response.status = status

        class Session:
            def __init__(self, *_args, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            def post(self, *_args, **_kwargs):
                return Response()

        return Session

    auth = OneAuth(brand="S")
    auth.get_access_token = returning("token")
    auth.get_guid = returning("guid")
    client = OneClient(auth)
    secret = f'{{"message": "Rate limit exceeded for vin {vin}"}}'

    async def refresh_error():
        try:
            await client.graphql_refresh_status(vin)
        except GraphQLError as error:
            return error
        return None

    with patch.object(client_mod.aiohttp, "ClientSession", fake_session(429, secret)):
        check(
            "default mode still returns None (pre-wake, confirm, websocket unchanged)",
            await client.graphql_request("SendPreWakeCommand", "query", {"guid": "g"}) is None,
        )
        error = await refresh_error()
        check("the refresh raises GraphQLError on HTTP 429", error is not None and error.status == 429)
        check("...recognised as rate limiting", error is not None and OneClient.is_rate_limited(error))
        check(
            "...with no response body or VIN in its message",
            error is not None and secret not in str(error) and vin not in str(error),
            str(error),
        )

    errors_body = json.dumps({"errors": [{"errorType": "Unauthorized", "message": "denied"}]})
    with patch.object(client_mod.aiohttp, "ClientSession", fake_session(200, errors_body)):
        error = await refresh_error()
        check(
            "a GraphQL error inside HTTP 200 also raises, and is not a rate limit",
            error is not None and error.status is None and not OneClient.is_rate_limited(error),
            str(error),
        )

    print("   -- a refused poll is neither recorded nor credited --")
    hass = new_hass()
    stub_config_entries(hass)
    refused = FakeVehicle("VINREFUSEDREFUSED")

    async def refuse():
        refused.polled += 1
        return False

    refused.poll_vehicle_refresh = refuse
    entry = fake_entry(options={"poll_interval": 2})
    coordinator = make_coordinator(hass, entry, [refused])
    coordinator.async_request_refresh = _noop
    hass.data[DOMAIN] = {"e1": {"coordinator": coordinator}}
    fired = []
    hass.bus.async_listen(EVENT_VEHICLE_POLLED, collect(fired.append))

    with fast_sleep(), fake_device_registry():
        await async_scheduled_poll(hass, entry)
        await hass.async_block_till_done()
    check("the vehicle was asked", refused.polled == 1)
    check("...but nothing was recorded, so the next tick tries again", poll_due(entry, refused.vin, timedelta(hours=2)))
    check("...no cause is pending", refused.vin not in coordinator.pending_causes)
    check("...and no event claims the vehicle was woken", fired == [])

    button = ToyotaButton(
        POLL_VEHICLE, "mdi:car-connected", coordinator, "poll_vehicle", "Poll vehicle", refused.vin
    )
    button.hass = hass
    message = None
    with fast_sleep(), fake_device_registry():
        try:
            await button.async_press()
        except HomeAssistantError as error:
            message = str(error)
    check("pressing Poll vehicle reports the refusal", message is not None and "rate-limiting" in message, str(message))


async def s11_hatch_lock_and_recalls():
    from toyota_na.vehicle.entity_types.ToyotaLockableOpening import (
        ToyotaLockableOpening,
    )
    from toyota_na.vehicle.entity_types.ToyotaNumeric import ToyotaNumeric

    from custom_components.toyota_na import lock, sensor
    from custom_components.toyota_na.patch_base_vehicle import RemoteRequestCommand
    from custom_components.toyota_na.patch_seventeen_cy_plus import (
        SeventeenCYPlusToyotaVehicle,
    )

    print("   -- hatch lock --")
    hass = new_hass()
    capable = FakeVehicle("JF2ZCACC1R8000001")
    plain = FakeVehicle("JF2ZCACC1R8000002")
    plain.capabilities = {}
    legacy = FakeVehicle("JF2ZCACC1R8000003")
    legacy.generation = ApiVehicleGeneration.CY17
    vehicles = [capable, plain, legacy]
    for v in vehicles:
        # Doors locked, hatch unlocked: the case where counting the hatch in
        # the doors would misreport them.
        v.features[VehicleFeatures.Trunk] = ToyotaLockableOpening(closed=True, locked=False)
    entry = fake_entry()
    coordinator = make_coordinator(hass, entry, vehicles)
    hass.data[DOMAIN] = {"e1": {"coordinator": coordinator}}

    locks = []
    await lock.async_setup_entry(hass, entry, lambda e, *a, **k: locks.extend(e))
    by_id = {x.unique_id: x for x in locks}
    for x in locks:
        x.hass = hass
        x.async_write_ha_state = lambda: None
    hatch = by_id.get("JF2ZCACC1R8000001-trunk_lock")
    check("hatch lock created for a capable vehicle", hatch is not None, str(sorted(by_id)))
    check("named Hatch", hatch is not None and hatch._attr_name == "Hatch")
    check("no hatch lock without the capability", "JF2ZCACC1R8000002-trunk_lock" not in by_id)
    check("no hatch lock on legacy 17CY", "JF2ZCACC1R8000003-trunk_lock" not in by_id)
    check("hatch reads unlocked", hatch is not None and hatch.is_locked is False)
    check("doors ignore the hatch once it has its own lock",
          by_id["JF2ZCACC1R8000001-door_lock"].is_locked is True)
    check("doors still count it where it has no lock of its own",
          by_id["JF2ZCACC1R8000002-door_lock"].is_locked is False)

    async def no_refresh(*_a, **_k):
        pass

    if hatch is not None:
        hatch._background_refresh = no_refresh
        await hatch.async_lock()
        await hatch.async_unlock()
    check("sends trunk-lock then trunk-unlock",
          capable.sent == [RemoteRequestCommand.TrunkLock, RemoteRequestCommand.TrunkUnlock],
          str(capable.sent))
    check("the vehicle takes both commands",
          SeventeenCYPlusToyotaVehicle._command_map[RemoteRequestCommand.TrunkLock] == "trunk-lock"
          and SeventeenCYPlusToyotaVehicle._command_map[RemoteRequestCommand.TrunkUnlock] == "trunk-unlock")

    print("   -- locking an already-locked vehicle --")
    seen = []

    def watch(entity, vehicle, fail=False):
        async def send(command):
            # What the entity shows while the command is in flight.
            seen.append((command, entity.is_locking, entity.is_unlocking))
            if fail:
                raise RuntimeError("refused")
        vehicle.send_command = send
        entity._background_refresh = no_refresh
        entity._heading_to = None

    doors = by_id["JF2ZCACC1R8000001-door_lock"]
    watch(doors, capable)
    await doors.async_lock()
    check("lock sent to locked doors is still sent", len(seen) == 1, str(seen))
    check("...but shows neither Locking nor Unlocking",
          seen and seen[-1][1:] == (False, False), str(seen))
    watch(hatch, capable)
    await hatch.async_lock()
    check("locking the unlocked hatch shows Locking",
          seen[-1][1:] == (True, False), str(seen[-1]))
    watch(hatch, capable)
    await hatch.async_unlock()
    check("unlocking the unlocked hatch shows no transition",
          seen[-1][1:] == (False, False), str(seen[-1]))
    watch(doors, capable)
    await doors.async_unlock()
    check("unlocking locked doors shows Unlocking",
          seen[-1][1:] == (False, True), str(seen[-1]))
    watch(hatch, capable, fail=True)
    raised = False
    try:
        await hatch.async_lock()
    except RuntimeError:
        raised = True
    check("a refused command raises and clears the transition",
          raised and not hatch.is_locking and not hatch.is_unlocking)

    print("   -- recall sensors --")
    recall = {"campaignId": "26V-001", "title": "Example", "vin": "JF2ZCACC1R8000001"}
    capable.features[VehicleFeatures.OpenRecalls] = ToyotaNumeric(1, "")
    capable.health_details = {VehicleFeatures.OpenRecalls: [recall]}
    capable.features[VehicleFeatures.ServiceCampaigns] = ToyotaNumeric(0, "")
    capable.health_details[VehicleFeatures.ServiceCampaigns] = []
    del plain.features[VehicleFeatures.OpenRecalls]
    del plain.features[VehicleFeatures.ServiceCampaigns]
    sensors = []
    await sensor.async_setup_entry(hass, entry, lambda e, *a, **k: sensors.extend(e))
    s_by_id = {x.unique_id: x for x in sensors}
    recalls = s_by_id.get("JF2ZCACC1R8000001-open_recalls")
    check("Open recalls sensor created", isinstance(recalls, sensor.ToyotaDetailsSensor))
    check("counts the entries", recalls is not None and recalls.state == 1)
    attrs = recalls.extra_state_attributes if recalls else None
    check("entries shown without the VIN",
          attrs == {"entries": [{"campaignId": "26V-001", "title": "Example"}]}, str(attrs))
    campaigns = s_by_id.get("JF2ZCACC1R8000001-service_campaigns")
    check("Service campaigns reads 0", campaigns is not None and campaigns.state == 0)
    from homeassistant.const import EntityCategory
    check("recall sensors are diagnostic",
          recalls is not None and campaigns is not None
          and recalls.entity_category == EntityCategory.DIAGNOSTIC
          and campaigns.entity_category == EntityCategory.DIAGNOSTIC)
    travelable = s_by_id.get("JF2ZCACC1R8000001-ev_travelable_distance")
    ev_range = s_by_id.get("JF2ZCACC1R8000001-ev_range")
    check("EV travelable distance is off by default on new installs",
          travelable is not None and travelable.entity_registry_enabled_default is False)
    check("...while EV range stays on",
          ev_range is not None and ev_range.entity_registry_enabled_default is True)
    plug = s_by_id.get("JF2ZCACC1R8000001-charging_plug")
    check("other code sensors stay uncategorised",
          plug is not None and plug.entity_category is None)
    check("no recall sensors where the report was not served",
          "JF2ZCACC1R8000002-open_recalls" not in s_by_id
          and "JF2ZCACC1R8000002-service_campaigns" not in s_by_id)

    print("   -- health report schedule --")

    class Client:
        def __init__(self, report=None, status=None, fail=False):
            self.health_reports = {}
            self.calls = 0
            self.report = report
            self.status = status
            self.fail = fail

        async def get_vehicle_health_report(self, _vin):
            self.calls += 1
            if self.fail:
                raise RuntimeError("403")
            return self.report

        async def get_vehicle_health_status(self, _vin):
            if self.fail:
                raise RuntimeError("403")
            return self.status

    def fresh(client):
        # Every refresh builds new vehicle objects, which is the case to cover.
        return SeventeenCYPlusToyotaVehicle(
            client, True, True, "Solterra", "2026", "JF2ZCACC1R8000001", "US"
        )

    report = {
        "recallsListExists": True,
        "safetyRecallsList": [],
        "serviceCampaignList": [],
        "serviceCampaigns": [{"id": 1}],
    }
    status = {
        "smartKeyBatStatus": "3",
        "smartKeyBatDesc": "",
        "smartKeyBatLastUpdTime": "2026-08-06T16:38:50.0000000Z",
        "vin": "JF2ZCACC1R8000001",
    }
    client = Client(report, status)
    first = fresh(client)
    await first._update_health_report()
    check("fetched on the first refresh", client.calls == 1)
    check("recalls counted from the list, not recallsListExists",
          first.features[VehicleFeatures.OpenRecalls].value == 0)
    check("campaigns from whichever list has entries",
          first.features[VehicleFeatures.ServiceCampaigns].value == 1)
    second = fresh(client)
    await second._update_health_report()
    check("not fetched again within the interval", client.calls == 1)
    check("a new vehicle object still gets the counts",
          second.features.get(VehicleFeatures.OpenRecalls) is not None)
    client.health_reports["JF2ZCACC1R8000001"]["fetched_at"] -= (
        SeventeenCYPlusToyotaVehicle.HEALTH_REPORT_INTERVAL_SECONDS
    )
    await fresh(client)._update_health_report()
    check("fetched again once due", client.calls == 2)

    check("key fob code read from the health status",
          first.features[VehicleFeatures.KeyFobBattery].value == "3")

    from custom_components.toyota_na import ev_codes
    check("plug code 32 reads Connecting", ev_codes.plug_status(32) == "Connecting")

    print("   -- key fob sensor --")
    kf_hass = new_hass()
    kf = FakeVehicle("JF2ZCACC1R8000001")
    kf.features[VehicleFeatures.KeyFobBattery] = first.features[VehicleFeatures.KeyFobBattery]
    kf.health_details = dict(first.health_details)
    odd = FakeVehicle("JF2ZCACC1R8000002")
    odd.features[VehicleFeatures.KeyFobBattery] = ToyotaNumeric("7", "")
    kf_entry = fake_entry()
    kf_coordinator = make_coordinator(kf_hass, kf_entry, [kf, odd])
    kf_hass.data[DOMAIN] = {"e1": {"coordinator": kf_coordinator}}
    kf_sensors = []
    await sensor.async_setup_entry(kf_hass, kf_entry, lambda e, *a, **k: kf_sensors.extend(e))
    kf_by_id = {x.unique_id: x for x in kf_sensors}
    fob = kf_by_id.get("JF2ZCACC1R8000001-key_fob_battery")
    check("Key fob battery sensor created", isinstance(fob, sensor.ToyotaCodeSensor))
    check("3 reads Good", fob is not None and fob.state == "Good", str(fob and fob.state))
    check("key fob battery is diagnostic",
          fob is not None and fob.entity_category == EntityCategory.DIAGNOSTIC)
    fob_attrs = fob.extra_state_attributes if fob else None
    check("attributes carry the code and a parsed last_reported",
          fob_attrs == {"code": "3", "last_reported": "2026-08-06T16:38:50+00:00"},
          str(fob_attrs))
    unknown = kf_by_id.get("JF2ZCACC1R8000002-key_fob_battery")
    import logging as _logging
    records = []

    class _Grab(_logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    grab = _Grab()
    _logging.getLogger("custom_components.toyota_na.ev_codes").addHandler(grab)
    try:
        state = unknown.state if unknown else None
    finally:
        _logging.getLogger("custom_components.toyota_na.ev_codes").removeHandler(grab)
    check("an unknown code shows as itself", state == "7", str(state))
    check("...and asks for it on #20", any("issues/20" in m for m in records), str(records))

    refused = Client(fail=True)
    v = fresh(refused)
    await v._update_health_report()
    await fresh(refused)._update_health_report()
    check("a refused report leaves the features absent",
          VehicleFeatures.OpenRecalls not in v.features)
    check("...and is not retried on every refresh", refused.calls == 1)

    print("   -- charging data updated --")
    ev = fresh(Client())
    ev._has_electric = True
    ev._parse_electric_status({
        "vehicleInfo": {
            "acquisitionDatetime": "2026-09-23T19:28:02Z",
            "chargeInfo": {"plugStatus": 12, "chargeRemainingAmount": 80},
        }
    })
    taken = ev.features.get(VehicleFeatures.ChargingLastUpdated)
    check("electric status time parsed as an epoch",
          taken is not None and taken.value == 1790191682.0, str(taken and taken.value))
    ev2 = fresh(Client())
    ev2._parse_electric_status({"vehicleInfo": {"chargeInfo": {"plugStatus": 12}}})
    check("absent when the reading has no time",
          VehicleFeatures.ChargingLastUpdated not in ev2.features)
    check("Charging last updated is a timestamp sensor",
          any(r["feature"] == VehicleFeatures.ChargingLastUpdated
              and r["key"] == "charging_last_updated" for r in __import__(
                  "custom_components.toyota_na.const", fromlist=["x"]).SENSORS))

    print("   -- vehicle listing wiring --")
    from custom_components.toyota_na import patch_vehicle

    class ListingClient:
        health_reports = {}

        async def get_user_vehicle_list(self):
            return [{
                "generation": "21MM",
                "remoteSubscriptionStatus": "ACTIVE",
                "evVehicle": True,
                "modelName": "Solterra",
                "modelYear": "2026",
                "vin": "JF2ZCACC1R8000001",
                "region": "US",
                "extendedCapabilities": {"trunkLockUnlockCapable": True},
            }]

        def __getattr__(self, _name):
            async def nothing(*_a, **_k):
                return None
            return nothing

    listed = await patch_vehicle.get_vehicles(ListingClient())
    check("listing carries capabilities to the vehicle",
          listed and listed[0].capabilities.get("trunkLockUnlockCapable") is True)


async def s12_network_outage():
    import aiohttp
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.toyota_na import button, sensor
    from custom_components.toyota_na import update_vehicles_status
    from custom_components.toyota_na.coordinator import (
        CONNECTION_RETRY_SECONDS,
        is_connection_error,
    )

    def outage():
        return aiohttp.ServerTimeoutError("Timeout while contacting DNS servers")

    print("   -- what counts as not reaching the servers --")
    wrapped = UpdateFailed("x")
    wrapped.__cause__ = outage()
    check("a timeout wrapped in UpdateFailed is a connection error", is_connection_error(wrapped))
    check("so is asyncio's TimeoutError", is_connection_error(asyncio.TimeoutError()))
    refused = UpdateFailed("x")
    refused.__cause__ = RuntimeError("500 Internal Server Error")
    check("a server error is not", not is_connection_error(refused))

    print("   -- retry backoff --")
    hass = new_hass()
    entry = fake_entry()
    vehicles = [FakeVehicle("JF2ZCACC1R8000001")]
    coordinator = make_coordinator(hass, entry, vehicles)
    coordinator.update_interval = timedelta(hours=1)
    failing = {"error": outage}

    async def update():
        if failing["error"] is not None:
            try:
                raise failing["error"]()
            except Exception as e:
                raise UpdateFailed(e) from e
        return vehicles

    coordinator.update_method = update
    delays = []
    for _ in range(5):
        try:
            await coordinator._async_update_data()
        except UpdateFailed as err:
            delays.append(err.retry_after)
    check("retries back off 1, 2, 5, 10, 10 minutes",
          delays == [60, 120, 300, 600, 600], str(delays))
    failing["error"] = None
    await coordinator._async_update_data()
    check("a successful read resets the backoff", coordinator.connection_failures == 0)
    coordinator.update_interval = timedelta(minutes=3)
    failing["error"] = outage
    capped = []
    for _ in range(3):
        try:
            await coordinator._async_update_data()
        except UpdateFailed as err:
            capped.append(err.retry_after)
    check("never longer than the refresh interval", capped == [60, 120, 180], str(capped))
    failing["error"] = lambda: RuntimeError("500 Internal Server Error")
    coordinator.connection_failures = 0
    try:
        await coordinator._async_update_data()
        other = "no error"
    except UpdateFailed as err:
        other = err.retry_after
    check("a server error keeps the normal schedule", other is None, str(other))

    print("   -- through Home Assistant's own refresh --")
    failing["error"] = outage
    coordinator.connection_failures = 0
    scheduled = []
    real_schedule = coordinator._schedule_refresh

    def spy_schedule():
        scheduled.append(coordinator._retry_after)
        real_schedule()

    coordinator._schedule_refresh = spy_schedule
    # Home Assistant only schedules for a coordinator with listeners, which in
    # real use are the entities.
    remove_listener = coordinator.async_add_listener(lambda: None)
    scheduled.clear()
    await coordinator.async_refresh()
    check("the read is marked failed", coordinator.last_update_success is False)
    check("Home Assistant schedules the next try a minute out", scheduled == [60], str(scheduled))
    remove_listener()
    coordinator._async_unsub_refresh()

    print("   -- while loading --")
    loading = make_coordinator(hass, fake_entry(), None)
    loading.update_interval = timedelta(hours=1)
    loading.update_method = update
    not_ready = None
    try:
        await loading.async_config_entry_first_refresh()
    except ConfigEntryNotReady as err:
        not_ready = err
    check("a failed load asks Home Assistant to retry", not_ready is not None)
    # Home Assistant only passes this on from 2026.11, so look at both ends.
    check("...on its own backoff, not ours",
          getattr(not_ready, "retry_after", None) is None
          and loading.last_exception.retry_after is None)
    try:
        await loading._async_update_data()
        after = None
    except UpdateFailed as err:
        after = err.retry_after
    check("once loaded, our delay applies again", after == 60, str(after))

    print("   -- buttons during an outage --")
    hass.data[DOMAIN] = {"e1": {"coordinator": coordinator}}
    buttons = []
    await button.async_setup_entry(hass, entry, lambda e, *a, **k: buttons.extend(e))
    b_by_id = {x.unique_id: x for x in buttons}
    check("Refresh stays available", b_by_id["JF2ZCACC1R8000001-refresh"].available is True)
    check("Poll vehicle stays available", b_by_id["JF2ZCACC1R8000001-poll_vehicle"].available is True)
    check("Horn stays available", b_by_id["JF2ZCACC1R8000001-horn"].available is True)
    sensors = []
    await sensor.async_setup_entry(hass, entry, lambda e, *a, **k: sensors.extend(e))
    readings_only = [x for x in sensors if x._key != "cloud_connection"]
    check("sensors go unavailable",
          readings_only and all(not x.available for x in readings_only))
    from custom_components.toyota_na import binary_sensor, device_tracker, lock

    def setup(module):
        added = []
        return module.async_setup_entry(
            hass, entry, lambda e, *a, **k: added.extend(e)
        ), added

    readings = {}
    for name, module in (("binary sensors", binary_sensor), ("trackers", device_tracker), ("locks", lock)):
        pending, added = setup(module)
        await pending
        readings[name] = added
    check("binary sensors go unavailable too",
          readings["binary sensors"] and all(not x.available for x in readings["binary sensors"]))
    check("location trackers go unavailable too",
          readings["trackers"] and all(not x.available for x in readings["trackers"]))
    check("locks stay usable",
          readings["locks"] and all(x.available for x in readings["locks"]))
    coordinator.last_update_success = True
    check("all come back once a read succeeds",
          all(x.available for x in readings["binary sensors"] + readings["trackers"]))
    coordinator.last_update_success = False
    coordinator.data = []
    check("with no vehicle known, Refresh is still available",
          b_by_id["JF2ZCACC1R8000001-refresh"].available is True)
    check("...but the commands aren't", b_by_id["JF2ZCACC1R8000001-horn"].available is False)

    print("   -- logging --")
    records = []

    class Grab(logging.Handler):
        def emit(self, record):
            records.append((record.levelno, record.getMessage(), record.exc_info is not None))

    grab = Grab()
    logger = logging.getLogger("custom_components.toyota_na")
    logger.addHandler(grab)
    old_level = logger.level
    logger.setLevel(logging.DEBUG)

    class Client:
        def __init__(self, error):
            self.error = error
            self.brand = get_brand("S")

        async def get_user_vehicle_list(self):
            raise self.error

    try:
        for error in (outage(), RuntimeError("500 Internal Server Error")):
            try:
                await update_vehicles_status(hass, Client(error), entry)
            except UpdateFailed:
                pass
    finally:
        logger.removeHandler(grab)
        logger.setLevel(old_level)
    net = [r for r in records if "Couldn't reach" in r[1]]
    check("an outage logs one warning, without a traceback",
          len(net) == 1 and net[0][0] == logging.WARNING and not net[0][2], str(net))
    check("...and its detail only at debug",
          any(r[0] == logging.DEBUG and r[2] for r in records))
    check("other failures still log the error with a traceback",
          any(r[0] == logging.ERROR and r[1] == "Error fetching data" and r[2] for r in records))

    async def logged_by_refresh(error):
        """Everything one failed refresh logs, Home Assistant's part included."""
        records.clear()
        c = ToyotaCoordinator(
            hass, logger, config_entry=entry, name=DOMAIN, update_interval=None,
            update_method=lambda: update_vehicles_status(hass, Client(error), entry),
        )
        logger.addHandler(grab)
        logger.setLevel(logging.DEBUG)
        try:
            await c.async_refresh()
        finally:
            logger.removeHandler(grab)
            logger.setLevel(old_level)
        return [r[1] for r in records if r[0] >= logging.WARNING]

    lines = await logged_by_refresh(outage())
    # Before 2026.12 Home Assistant has no quieter way to report this.
    expected = 1 if hasattr(update_coordinator, "UpdateFailedUnreachable") else 2
    check("an outage logs nothing beyond that warning on 2026.12+", len(lines) == expected, str(lines))
    lines = await logged_by_refresh(RuntimeError("500 Internal Server Error"))
    check("a server error is still logged by Home Assistant too", len(lines) == 2, str(lines))


async def s13_brand_images():
    # HA 2026.3+ serves custom_components/<domain>/brand/ ahead of the brands
    # CDN. Every image falls back to icon.png, so it is the one HA needs; the
    # sizes are the brands repository's rules, which HA itself doesn't enforce.
    import custom_components
    from homeassistant.components.brands import _read_brand_file
    from homeassistant.components.brands.const import ALLOWED_IMAGES

    hass = new_hass()
    loader.async_setup(hass)
    integration = await hass.async_add_executor_job(
        loader.Integration.resolve_from_root, hass, custom_components, DOMAIN
    )
    brand_dir = Path(integration.file_path) / "brand"
    images = sorted(brand_dir.glob("*.png")) if brand_dir.is_dir() else []
    if not images:
        print("  (no brand images yet; Home Assistant uses the brands CDN)")
        return

    check("HA sees the brand directory", integration.has_branding)
    check("brand/ has icon.png, the fallback for every image",
          (brand_dir / "icon.png").is_file())
    for image in images:
        data = image.read_bytes()
        check(f"{image.name} is a name HA serves", image.name in ALLOWED_IMAGES)
        check(f"{image.name} is a PNG", data[:8] == b"\x89PNG\r\n\x1a\n")
        width = int.from_bytes(data[16:20], "big")
        height = int.from_bytes(data[20:24], "big")
        scale = 2 if "@2x" in image.name else 1
        if "icon" in image.name:
            check(f"{image.name} is {256 * scale}x{256 * scale}",
                  (width, height) == (256 * scale, 256 * scale), f"{width}x{height}")
        else:
            check(f"{image.name}'s shortest side is {128 * scale}-{256 * scale}",
                  128 * scale <= min(width, height) <= 256 * scale, f"{width}x{height}")
            check(f"{image.name} is at most {1024 * scale} wide",
                  width <= 1024 * scale, f"{width}x{height}")
        check(f"HA serves {image.name} from brand/",
              _read_brand_file(brand_dir, image.name) == data)


async def s14_brand_choice():
    # Everything that identifies an existing entry treats Toyota, and a
    # missing brand, as it did before brands existed.
    from custom_components.toyota_na.const import BRAND

    def form_default(result):
        for key in result["data_schema"].schema:
            if key == BRAND:
                return key.default()

    async def open_form(data):
        flow = config_flow.ToyotaNAConfigFlow()
        flow.hass = new_hass()
        return form_default(await flow.async_step_reauth(data))

    check("reauth of a Toyota entry stays Toyota",
          await open_form({BRAND: "T", "email": "a@b.c"}) == "T")
    check("reauth of an entry from before brands stays Toyota",
          await open_form({"email": "a@b.c"}) == "T")
    check("reauth of a Subaru entry stays Subaru",
          await open_form({BRAND: "S", "email": "a@b.c"}) == "S")
    check("an entry with no brand still sets up as Toyota",
          get_brand(None).code == "T")
    unique_id = config_flow.ToyotaNAConfigFlow._unique_id
    check("a Toyota entry keeps its unprefixed unique_id",
          unique_id({BRAND: "T", "email": "a@b.c"}) == f"{DOMAIN}:a@b.c")
    check("so does an entry from before brands",
          unique_id({"email": "a@b.c"}) == f"{DOMAIN}:a@b.c")
    check("a Subaru entry keeps its prefixed unique_id",
          unique_id({BRAND: "S", "email": "a@b.c"}) == f"{DOMAIN}:S:a@b.c")


async def s15_sign_in_failures():
    # A rejected sign-in must say why at the default log level, without the
    # response body, which can carry account details.
    import json

    from toyota_na.exceptions import AuthError, LoginError

    from custom_components.toyota_na.const import BRAND
    from custom_components.toyota_na.oneapi import OneAuth, OneClient, auth as auth_mod

    secret = "someone@example.com"
    body = json.dumps({"code": 401, "message": f"Login failure for {secret}"})

    class Response:
        status = 401

        async def text(self):
            return body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    class Session:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        def post(self, *_args, **_kwargs):
            return Response()

    records = []

    class Grab(logging.Handler):
        def emit(self, record):
            records.append((record.levelno, record.getMessage()))

    grab = Grab()
    logger = logging.getLogger("custom_components.toyota_na")
    logger.addHandler(grab)
    old_level = logger.level
    logger.setLevel(logging.DEBUG)
    raised = None
    try:
        with patch.object(auth_mod.aiohttp, "ClientSession", Session):
            try:
                await OneAuth(brand="S").authorize("u", "p")
            except LoginError as error:
                raised = error
    finally:
        logger.removeHandler(grab)
        logger.setLevel(old_level)

    check("a rejected sign-in raises LoginError", raised is not None)
    loud = [r for r in records if r[0] >= logging.WARNING]
    check("...logs the brand and HTTP status as an error",
          any(r[0] == logging.ERROR and "Subaru" in r[1] and "HTTP 401" in r[1] for r in loud),
          str(loud))
    check("...with no response body above debug",
          not any(secret in r[1] for r in loud), str(loud))
    check("...and the body still at debug",
          any(r[0] == logging.DEBUG and secret in r[1] for r in records))

    print("   -- blocked before the credentials were checked --")
    from custom_components.toyota_na.oneapi import LoginBlocked

    async def sign_in(status, text):
        nonlocal body
        body = text
        Response.status = status
        records.clear()
        logger.addHandler(grab)
        logger.setLevel(logging.DEBUG)
        try:
            with patch.object(auth_mod.aiohttp, "ClientSession", Session):
                try:
                    await OneAuth(brand="S").authorize("u", "p")
                except LoginError as error:
                    return error
        finally:
            logger.removeHandler(grab)
            logger.setLevel(old_level)
        return None

    gateway = await sign_in(403, '{"message":"Forbidden"}')
    check("a gateway 403 raises LoginBlocked", isinstance(gateway, LoginBlocked), repr(gateway))
    check("...and says so in the log",
          any(r[0] == logging.ERROR and "blocked before" in r[1] and "HTTP 403" in r[1]
              for r in records), str(records))
    html = await sign_in(403, "<html><body>Request blocked</body></html>")
    check("an HTML 403 is a block too", isinstance(html, LoginBlocked), repr(html))
    forgerock = await sign_in(
        403, json.dumps({"code": 403, "reason": "Forbidden", "message": "Account locked"})
    )
    check("a ForgeRock 403 is a refusal, not a block",
          isinstance(forgerock, LoginError) and not isinstance(forgerock, LoginBlocked),
          repr(forgerock))
    wrong = await sign_in(401, json.dumps({"code": 401, "reason": "Unauthorized"}))
    check("a 401 is never a block", not isinstance(wrong, LoginBlocked), repr(wrong))

    print("   -- login server failing --")
    from custom_components.toyota_na.oneapi import LoginServerError

    outage = await sign_in(500, '{"message": "Internal server error"}')
    check("a 500 raises LoginServerError", isinstance(outage, LoginServerError), repr(outage))
    check("...and the log says it is the service's side",
          any(r[0] == logging.ERROR and "returned an error" in r[1] and "HTTP 500" in r[1]
              for r in records), str(records))
    check("...with no response body above debug",
          not any("Internal server error" in r[1] for r in records if r[0] >= logging.WARNING),
          str(records))
    gateway_down = await sign_in(503, "<html>Service Unavailable</html>")
    check("a 503 is a server error too", isinstance(gateway_down, LoginServerError),
          repr(gateway_down))
    check("a 401 is never a server error", not isinstance(wrong, LoginServerError), repr(wrong))
    check("a 403 block is not a server error", not isinstance(gateway, LoginServerError),
          repr(gateway))

    print("   -- what the form shows --")

    async def refuse(*_args, **_kwargs):
        raise LoginError()

    flow = config_flow.ToyotaNAConfigFlow()
    flow.hass = new_hass()
    with patch.object(OneAuth, "authorize", refuse):
        result = await flow.async_step_user(
            {BRAND: "S", "username": "u", "password": "p"}
        )
    check("a refused password shows not_logged_in",
          result["errors"] == {"base": "not_logged_in"}, str(result["errors"]))
    with patch.object(flow, "async_get_entry_data", refuse):
        result = await flow.async_step_otp({"code": "123456"})
    check("a refused code shows otp_not_logged_in",
          result["errors"] == {"base": "otp_not_logged_in"}, str(result["errors"]))

    async def block(*_args, **_kwargs):
        raise LoginBlocked()

    flow = config_flow.ToyotaNAConfigFlow()
    flow.hass = new_hass()
    with patch.object(OneAuth, "authorize", block):
        result = await flow.async_step_user(
            {BRAND: "S", "username": "u", "password": "p"}
        )
    check("a blocked sign-in shows login_blocked",
          result["errors"] == {"base": "login_blocked"}, str(result["errors"]))
    with patch.object(flow, "async_get_entry_data", block):
        result = await flow.async_step_otp({"code": "123456"})
    check("...at the code step too",
          result["errors"] == {"base": "login_blocked"}, str(result["errors"]))

    async def fail(*_args, **_kwargs):
        raise LoginServerError()

    flow = config_flow.ToyotaNAConfigFlow()
    flow.hass = new_hass()
    with patch.object(OneAuth, "authorize", fail):
        result = await flow.async_step_user(
            {BRAND: "S", "username": "u", "password": "p"}
        )
    check("a server error shows login_server_error",
          result["errors"] == {"base": "login_server_error"}, str(result["errors"]))
    with patch.object(flow, "async_get_entry_data", fail):
        result = await flow.async_step_otp({"code": "123456"})
    check("...at the code step too",
          result["errors"] == {"base": "login_server_error"}, str(result["errors"]))
    with patch.object(OneAuth, "login", fail):
        flow.client = OneClient(OneAuth(brand="S"))
        flow.user_info = {"username": "u", "password": "p"}
        flow.otp_info = {"code": "123456"}
        errors = {}
        await flow.async_get_entry_data(flow.client, errors)
    check("...and when the code is exchanged for tokens",
          errors == {"base": "login_server_error"}, str(errors))
    strings = json.loads(
        (REPO / "custom_components/toyota_na/translations/en.json").read_text()
    )["config"]["error"]
    check("the sign-in error points at the brand",
          "brand" in strings["not_logged_in"], strings["not_logged_in"])
    check("every error the flow sets has a message",
          {"not_logged_in", "otp_not_logged_in", "login_blocked", "login_server_error",
           "unknown"} <= strings.keys())


async def s16_device_info():
    # A dict is only a compatibility layer from HA 2026.11, where DeviceInfo
    # became a dataclass; before it, DeviceInfo(...) builds the TypedDict.
    from homeassistant.helpers.device_registry import DeviceInfo

    hass = new_hass()
    vehicle = FakeVehicle("JF2ZCACC1R8000001")
    entry = fake_entry()
    coordinator = make_coordinator(hass, entry, [vehicle])
    coordinator.brand = "S"
    hass.data[DOMAIN] = {"e1": {"coordinator": coordinator}}
    added = []
    module = __import__("custom_components.toyota_na.sensor", fromlist=["x"])
    await module.async_setup_entry(
        hass, entry, lambda entities, *a, **k: added.extend(entities)
    )
    info = added[0].device_info

    def field(name):
        return getattr(info, name) if hasattr(info, name) else info[name]

    if isinstance(DeviceInfo, type) and not issubclass(DeviceInfo, dict):
        check("device_info is a DeviceInfo, not a dict",
              isinstance(info, DeviceInfo) and not isinstance(info, dict), type(info).__name__)
    else:
        check("device_info is the DeviceInfo TypedDict", isinstance(info, dict))
    check("device_info identifies the vehicle by VIN",
          field("identifiers") == {(DOMAIN, vehicle.vin)})
    check("...with its brand as manufacturer", field("manufacturer") == get_brand("S").manufacturer,
          str(field("manufacturer")))
    check("...and the VIN as serial number", field("serial_number") == vehicle.vin)


async def s17_cloud_connection():
    import json

    import aiohttp
    from homeassistant.components.sensor import SensorDeviceClass
    from homeassistant.const import EntityCategory
    from homeassistant.exceptions import ConfigEntryAuthFailed
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.toyota_na import sensor
    from custom_components.toyota_na.coordinator import CLOUD_STATUSES

    hass = new_hass()
    entry = fake_entry()
    reauths = []
    entry.async_start_reauth_if_available = lambda _hass: reauths.append(True)
    # A reauth flow left open by the sign-in request, and the flow manager
    # Home Assistant would abort it through.
    open_flows = {}
    entry.async_get_active_flows = lambda _hass, sources: (
        f for f in open_flows.values() if f["context"]["source"] in sources
    )
    hass.config_entries = types.SimpleNamespace(
        flow=types.SimpleNamespace(async_abort=lambda flow_id: open_flows.pop(flow_id))
    )
    vehicles = [
        FakeVehicle("JF2ZCACC1R8000001"),
        FakeVehicle("JF2ZCACC1R8000002", subscribed=False),
    ]
    coordinator = make_coordinator(hass, entry, vehicles)
    hass.data[DOMAIN] = {"e1": {"coordinator": coordinator}}
    sensors = []
    await sensor.async_setup_entry(hass, entry, lambda e, *a, **k: sensors.extend(e))
    cloud = {x.vin: x for x in sensors if x._key == "cloud_connection"}

    print("   -- the entity --")
    check("one per vehicle, subscribed or not", len(cloud) == 2, str(sorted(cloud)))
    entity = cloud["JF2ZCACC1R8000001"]
    check("keyed {vin}-cloud_connection",
          entity.unique_id == "JF2ZCACC1R8000001-cloud_connection", entity.unique_id)
    check("an enum sensor", entity.device_class == SensorDeviceClass.ENUM)
    check("...listing every state", entity.options == list(CLOUD_STATUSES), str(entity.options))
    check("a diagnostic", entity.entity_category == EntityCategory.DIAGNOSTIC)
    check("named Cloud connection", entity.name == "Cloud connection", str(entity.name))
    # native_value, not state: state resolves the translation key, which
    # needs the entity added to a platform.
    check("starts connected", entity.native_value == "connected", str(entity.native_value))
    strings = json.loads(
        (REPO / "custom_components/toyota_na/translations/en.json").read_text()
    )
    labels = strings.get("entity", {}).get("sensor", {}).get("cloud_connection", {}).get("state", {})
    check("every state has a label", set(labels) == set(CLOUD_STATUSES), str(labels))

    print("   -- through Home Assistant's own refresh --")
    failing = {"error": None}

    async def update():
        error = failing["error"]
        if error is None:
            return vehicles
        if isinstance(error, ConfigEntryAuthFailed):
            raise error
        try:
            raise error
        except Exception as e:
            raise UpdateFailed(e) from e

    coordinator.update_method = update
    pushes = []
    remove_listener = coordinator.async_add_listener(lambda: pushes.append(entity.native_value))

    async def refresh(error):
        failing["error"] = error
        pushes.clear()
        await coordinator.async_refresh()
        coordinator._async_unsub_refresh()
        return entity.native_value

    state = await refresh(aiohttp.ServerTimeoutError("Timeout while contacting DNS servers"))
    check("a network failure is unreachable", state == "unreachable", state)
    check("...pushed to the entity", pushes == ["unreachable"], str(pushes))
    check("...which stays available", entity.available is True)
    state = await refresh(RuntimeError("500 Internal Server Error"))
    check("a server error after it is service_error", state == "service_error", state)
    check("...pushed although Home Assistant skips failure after failure",
          pushes == ["service_error"], str(pushes))
    state = await refresh(RuntimeError("500 Internal Server Error"))
    check("the same failure again pushes nothing", pushes == [], str(pushes))
    state = await refresh(ConfigEntryAuthFailed("token rejected"))
    check("a rejected sign-in is sign_in_required", state == "sign_in_required", state)
    check("...pushed to the entity", pushes == ["sign_in_required"], str(pushes))
    check("...and reauth is started", reauths == [True], str(reauths))
    open_flows["f1"] = {"flow_id": "f1", "context": {"source": "reauth"}}
    state = await refresh(None)
    check("a successful read is connected again", state == "connected", state)
    check("...pushed to the entity", pushes == ["connected"], str(pushes))
    check("...and the readings come back", coordinator.last_update_success is True)
    check("...and the stale sign-in request is withdrawn", open_flows == {}, str(open_flows))
    open_flows["f2"] = {"flow_id": "f2", "context": {"source": "reauth"}}
    await refresh(None)
    check("a read that requested no sign-in leaves flows alone", "f2" in open_flows, str(open_flows))
    remove_listener()


async def s18_token_refresh_race():
    # bhaggs/ha-toyota-na#29: the server rotates the refresh token on every
    # use, so a second refresh sending the same one is refused as
    # invalid_grant. Two callers finding the tokens due at once must not both
    # send it.
    import json

    from toyota_na.exceptions import TokenExpired

    from custom_components.toyota_na.oneapi import OneAuth

    now = time.time()
    server = {"refresh": "r0", "issued": 0, "sent": []}

    async def token_request(self, data):
        server["sent"].append(data["refresh_token"])
        # Yield, as a real request would, so a second caller can get in.
        for _ in range(3):
            await REAL_SLEEP(0)
        if data["refresh_token"] != server["refresh"]:
            self._raise_token_failure(400, json.dumps({"error": "invalid_grant"}))
        server["issued"] += 1
        server["refresh"] = f"r{server['issued']}"
        self._extract_tokens({
            "id_token": "id", "access_token": f"a{server['issued']}",
            "refresh_token": server["refresh"], "expires_in": 3600,
        })

    def tokens(expires_at, updated_at):
        return {
            "access_token": "a0", "refresh_token": "r0", "id_token": "id",
            "expires_at": expires_at, "updated_at": updated_at, "guid": "g",
        }

    with patch.object(OneAuth, "_token_request", token_request), patch.object(
        OneAuth, "_decode_id_token", lambda self: {"sub": "g"}
    ):
        # Due for the proactive refresh, as at 09:15:16 in the report.
        auth = OneAuth(brand="S", initial_tokens=tokens(now + 3000, now - 400))
        results = await asyncio.gather(
            auth.get_access_token(), auth.get_access_token(), return_exceptions=True
        )
        check("two callers due at once both succeed",
              not any(isinstance(r, Exception) for r in results), str(results))
        check("...with one refresh sent", server["sent"] == ["r0"], str(server["sent"]))
        check("...and both get the new token", results == ["a1", "a1"], str(results))
        check("...which is kept for the next refresh", auth._refresh_token == "r1")

        server["sent"].clear()
        check("a fresh token sends nothing", await auth.get_access_token() == "a1"
              and server["sent"] == [], str(server["sent"]))

        # Expired outright: still one refresh between them.
        server.update(refresh="r0", issued=0, sent=[])
        auth = OneAuth(brand="S", initial_tokens=tokens(now - 10, now - 4000))
        results = await asyncio.gather(
            auth.get_access_token(), auth.get_access_token(), return_exceptions=True
        )
        check("an expired token is refreshed once for both",
              results == ["a1", "a1"] and server["sent"] == ["r0"],
              f"{results} {server['sent']}")

        # A refresh token the server really has revoked is still reported.
        server.update(refresh="revoked", issued=0, sent=[])
        auth = OneAuth(brand="S", initial_tokens=tokens(now - 10, now - 4000))
        raised = None
        try:
            await auth.get_access_token()
        except Exception as e:
            raised = e
        check("a revoked refresh token still asks for a sign-in",
              isinstance(raised, TokenExpired), repr(raised))


SECTIONS = [
    ("1. async_setup, services, options flow", s1_setup_and_services),
    ("2. interval options matrix", s2_interval_matrix),
    ("3. every platform sets up", s3_platforms),
    ("4. buttons, and the Refresh press", s4_buttons),
    ("5. scheduled poll guard", s5_scheduled_poll_guard),
    ("6. async_setup_entry wiring, timer, logging", s6_setup_entry_wiring),
    ("7. poll interval as a staleness floor", s7_staleness_floor),
    ("8. cause routing for Activity details", s8_cause_routing),
    ("9. Activity details end to end, through the recorder and logbook", s9_logbook_end_to_end),
    ("10. refused polls are not counted", s10_refused_polls),
    ("11. hatch lock, recall, key fob and charging-time sensors", s11_hatch_lock_and_recalls),
    ("12. a network outage", s12_network_outage),
    ("13. brand images", s13_brand_images),
    ("14. existing entries keep their brand", s14_brand_choice),
    ("15. sign-in failures say why", s15_sign_in_failures),
    ("16. device info", s16_device_info),
    ("17. cloud connection sensor", s17_cloud_connection),
    ("18. concurrent token refreshes", s18_token_refresh_race),
]


async def main() -> int:
    from homeassistant.const import __version__

    print(f"Home Assistant {__version__}, Python {sys.version.split()[0]}")
    for title, section in SECTIONS:
        print(f"\n== {title} ==")
        try:
            await section()
        except Exception:
            FAILED.append(f"{title} (crashed)")
            traceback.print_exc()
    for hass in HASSES:
        try:
            await hass.async_stop()
        except Exception:
            pass

    print()
    if FAILED:
        print(f"FAILED ({len(FAILED)}):")
        for label in FAILED:
            print(f"  - {label}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
