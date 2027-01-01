# ha-toyota-na — SubaruConnect for Home Assistant

Home Assistant integration for **SubaruConnect** vehicles in North America: Solterra, Trailseeker, and Uncharted (MY23+).

This is a fork of [widewing/ha-toyota-na](https://github.com/widewing/ha-toyota-na) focused on the Subaru experience. Toyota and Lexus vehicles are still supported, but changes and improvements from this fork have not been tested on those vehicles — see [Toyota vehicles](#toyota-vehicles).

> **Unofficial and reverse-engineered.** Subaru publishes no API documentation. The
> login tenant, brand headers, and account bootstrap were recovered from the
> SubaruConnect Android app by [@adepssimius](https://github.com/adepssimius)
> and [@keithnet](https://github.com/keithnet) — see [Credits](#credits). Subaru
> can change or break any of it without notice.

> [!NOTE]
> This integration is for Subaru's EVs only (those which use the SubaruConnect app). For Subaru's gas and PHEV models, use the official [`subaru`](https://www.home-assistant.io/integrations/subaru/) integration instead.

## Installation

Requires Home Assistant 2026.8 or later.

<!-- ha-marketplace:exclude-start -->
**Home Assistant 2026.11 and later**, through the built-in Marketplace:

[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=bhaggs&repository=ha-toyota-na&category=integration)

Or add it by hand:

1. **Settings → Marketplace → Add from link**
2. Enter `https://github.com/bhaggs/ha-toyota-na` and select **Add**. The first
   time, the Marketplace asks you to connect a GitHub account.
3. Open **Subaru / Toyota (North America)** and select **Install**. Setup opens
   straight away, with no restart.

**Home Assistant 2026.8 to 2026.10**, through
[HACS](https://hacs.xyz/docs/setup/download):

1. HACS → ⋮ → **Custom repositories**
2. Add `https://github.com/bhaggs/ha-toyota-na` as an **Integration**
3. Install **Subaru / Toyota (North America)**, then restart Home Assistant
4. **Settings → Devices & Services → Add Integration**, search for
   *Subaru / Toyota (North America)*

Upgrading to 2026.11 moves a HACS install into the Marketplace on its own; there
is nothing to redo.
<!-- ha-marketplace:exclude-end -->

On the sign-in form, change **Brand** to **Subaru**. It starts on Toyota,
and Subaru credentials are rejected there. Sign in with your SubaruConnect username
and password, and enter the one-time code sent to your email or phone.

To test prereleases on 2026.11 or later, turn them on for this repository:
**Settings → Devices & Services → Marketplace**, open the repository's device, enable the
**Pre-release** entity (it starts disabled), then turn the switch on.

Releases are versioned `2.7.0-subaru.N`, marking the upstream release this fork
is built on.

## What you get

Most of this requires an active Remote Services subscription. An entity is only
created when the vehicle reports its reading, so what you see can vary by model.

`<car>` stands for the vehicle's device name, such as `2026_solterra`, with the
area in front if one is assigned (see [Entity IDs and Sensor
Names](#entity-ids-and-sensor-names)).

### Controls

| Entity | Entity ID | What it does |
|---|---|---|
| Doors | `lock.<car>_doors` | Locks and unlocks the doors. |
| Hatch | `lock.<car>_hatch` | Locks and unlocks the hatch on its own. Only offered where the vehicle takes the command. |
| Remote start | `switch.<car>_remote_start` | Starts climate preconditioning with the settings saved in the app, despite the name: the command the backend takes is `engine-start`. The switch currently turns itself back off after a few seconds while climate keeps running ([#6](https://github.com/bhaggs/ha-toyota-na/issues/6)). |
| Hazards | `button.<car>_hazards` | Flashes the hazard lights. The vehicle stops them after about a minute on its own. |
| Buzzer | `button.<car>_buzzer` | A short beep from the vehicle's external speaker, for finding it in a parking lot. |
| Horn | `button.<car>_horn` | Two short chirps of the horn. Louder than the buzzer. |
| Headlights | `button.<car>_headlights` | Turns on the headlights. The vehicle turns them off itself. |
| Refresh | `button.<car>_refresh` | Re-reads what the servers already hold. Never contacts the vehicle, so it costs nothing. |
| Poll vehicle | `button.<car>_poll_vehicle` | Wakes the vehicle and tells it to upload fresh state. The only control that touches the vehicle: see [Polling and the 12V battery](#polling-and-the-12v-battery). |

The locks, Remote start, and every button are also available as services.

### Sensors

| Entity | Entity ID | What it does |
|---|---|---|
| EV battery | `sensor.<car>_ev_battery` | Battery level, %. |
| EV range | `sensor.<car>_ev_range` | Estimated range on the current charge, in your account's unit. |
| EV range with A/C | `sensor.<car>_ev_range_with_a_c` | Estimated range with the climate running. |
| Charging | `binary_sensor.<car>_charging` | On while the charging cable is latched in, on AC or DC. |
| Charging plug | `sensor.<car>_charging_plug` | The charge port: *Unplugged*, *Connecting*, *Plugged in*, *Charging*, *Charging ended* or *DC charging*. See [Charging sensor values](#charging-sensor-values). |
| Charging connector | `sensor.<car>_charging_connector` | The cable latch: *Disconnected*, *Unlocked* or *Locked*. |
| Charging type | `sensor.<car>_charging_type` | Reads 15 on every vehicle so far, so it isn't decoded. Use Charging plug to tell AC from DC. If yours shows anything else, please post it on [#3](https://github.com/bhaggs/ha-toyota-na/issues/3). |
| Charging time remaining | `sensor.<car>_charging_time_remaining` | Minutes until charging completes, counting down. |
| Charging finishes | `sensor.<car>_charging_finishes` | The estimated date and time charging completes. |
| Charging last updated | `sensor.<car>_charging_last_updated` | When the vehicle took its battery and charging readings. |
| Front driver door | `binary_sensor.<car>_front_driver_door` | Open or closed. |
| Front passenger door | `binary_sensor.<car>_front_passenger_door` | Open or closed. |
| Rear driver door | `binary_sensor.<car>_rear_driver_door` | Open or closed. |
| Rear passenger door | `binary_sensor.<car>_rear_passenger_door` | Open or closed. |
| Front driver door lock | `binary_sensor.<car>_front_driver_door_lock` | Locked or unlocked. |
| Front passenger door lock | `binary_sensor.<car>_front_passenger_door_lock` | Locked or unlocked. |
| Rear driver door lock | `binary_sensor.<car>_rear_driver_door_lock` | Locked or unlocked. |
| Rear passenger door lock | `binary_sensor.<car>_rear_passenger_door_lock` | Locked or unlocked. |
| Front driver window | `binary_sensor.<car>_front_driver_window` | Open or closed. |
| Front passenger window | `binary_sensor.<car>_front_passenger_window` | Open or closed. |
| Rear driver window | `binary_sensor.<car>_rear_driver_window` | Open or closed. |
| Rear passenger window | `binary_sensor.<car>_rear_passenger_window` | Open or closed. |
| Hood | `binary_sensor.<car>_hood` | Open or closed. |
| Hatch | `binary_sensor.<car>_hatch` | Open or closed.¹ |
| Hatch lock | `binary_sensor.<car>_hatch_lock` | Locked or unlocked.¹ |
| Moonroof | `binary_sensor.<car>_moonroof` | Open or closed, where fitted. |
| Location | `device_tracker.<car>_location` | Where the vehicle is now: home, away or a zone. |
| Last parked location | `device_tracker.<car>_last_parked_location` | Where the vehicle was last parked. Both come from the same report, so they usually agree. |
| Odometer | `sensor.<car>_odometer` | Total distance driven. |
| Trip A | `sensor.<car>_trip_a` | Trip meter A, as shown in the vehicle. |
| Trip B | `sensor.<car>_trip_b` | Trip meter B, as shown in the vehicle. |
| Last updated | `sensor.<car>_last_updated` | When the vehicle last uploaded its telemetry: odometer, trips and location. See ["Last updated" looks out of date](#last-updated-looks-out-of-date). |

¹ Installs from before `2.7.0-subaru.19` keep their original IDs,
`binary_sensor.<car>_trunk` and `binary_sensor.<car>_trunk_lock`: Home Assistant
doesn't change an entity's ID when its name changes.

### Diagnostic

| Entity | Entity ID | What it does |
|---|---|---|
| Next service | `sensor.<car>_next_service` | Distance until the next scheduled service. |
| Open recalls | `sensor.<car>_open_recalls` | The number of open safety recalls, with the details as an attribute. |
| Service campaigns | `sensor.<car>_service_campaigns` | The number of open service campaigns, with the details as an attribute. |
| Key fob battery | `sensor.<car>_key_fob_battery` | The key fob battery as the app's *Health* tab shows it, such as *Good*. Its `last_reported` attribute says when the vehicle last reported it, which can be weeks ago. |
| Cloud connection | `sensor.<car>_cloud_connection` | How the last read from the servers went: *Connected*, *Unreachable* (no network or DNS), *Service error* (the servers answered with an error) or *Sign-in required*. Stays available while the other readings are unavailable, so automations can alert on it. Shows unavailable only while the integration itself isn't loaded, so treat that as down too. |

### Charging sensor values

The gateway reports charging state as bare numbers, with no published list of
what they mean. The integration translates the ones seen on real vehicles, by
this integration's users. Anything else shows as
the raw number. Each of these sensors also carries
its number as a `code` attribute.

**Charging plug**: the charge port.

| State | Code | Seen when |
|---|---|---|
| Unplugged | 12 | No cable. |
| Connecting | 32 | Just plugged in, before charging starts or a schedule takes over. Seen for about two minutes. |
| Plugged in | 36 | Plugged in but not charging, such as waiting on a charge schedule. |
| Charging | 40 | Charging from an AC charger (confirmed on Level 1). |
| Charging ended | 45 | Still plugged in after a session stops. It doesn't say why: a full battery and a charger losing power both read 45. |
| DC charging | 56 | DC fast charging started by Plug & Charge. |
| DC charging | 60 | DC fast charging started from the app. |

**Charging connector**: the latch that holds the cable in.

| State | Code | Seen when |
|---|---|---|
| Disconnected | 2 | No cable. |
| Unlocked | 4 | Latch released. |
| Locked | 5 | Cable latched, as it is while charging, on AC or DC. |

The **Charging** binary sensor is on when the connector reads Locked. That
measures the latch rather than the flow of power, so to tell whether the vehicle
is actually charging, and whether on AC or DC, use Charging plug.

**Charging type**: always 15 so far: unplugged, on Level 1, and throughout a DC
fast charge. These vehicles don't appear to fill it in, so don't build
automations on it; Charging plug tells AC from DC. If yours ever shows anything
other than 15, please add it to
[#3](https://github.com/bhaggs/ha-toyota-na/issues/3).

In automations, match the `code` attribute rather than the state. The words may
be reworded as more is learned; the codes won't change.

```yaml
# Notify when a charging session stops
triggers:
  - trigger: state
    entity_id: sensor.solterra_charging_plug
    attribute: code
    to: 45
```

These readings change only when the vehicle reports, so they can lag while it's
parked. See ["Last updated" looks out of date](#last-updated-looks-out-of-date).
A value the integration doesn't recognise is logged once, with a request to
report it on [#3](https://github.com/bhaggs/ha-toyota-na/issues/3).

### Known gaps

- **`Charging type`** always reads 15, even while DC fast charging. See
  [Charging sensor values](#charging-sensor-values).
- **Key fob battery** only knows *Good* so far, and the vehicle reports it
  rarely: check `last_reported`. If your app shows anything else, please add it
  to [#20](https://github.com/bhaggs/ha-toyota-na/issues/20).

## Polling and the 12V battery

Two things happen on a timer, and only one of them touches the vehicle.

| | What it does | Cost to the vehicle | Default |
|---|---|---|---|
| **Refresh** | Reads state the servers already hold | Nothing — the vehicle is never contacted | every 10 minutes |
| **Poll vehicle** | Wakes the telematics unit and tells it to upload | Draws on the 12V battery | every 2 hours |

Both are configurable. Go to **Settings → Devices & Services → Subaru / Toyota
(North America) → Configure**, and set either to **0 to turn it off entirely**.

**About 5 minutes is the recommended minimum for Refresh.** No limit is
published, but the servers do refuse requests they consider too frequent (`429
Too Many Requests`); the refusals seen so far came from polling the vehicle
several times within a few minutes.

The poll interval is a **staleness floor, not a fixed cadence**: it wakes the
vehicle only if nothing has polled it for that long. The Poll vehicle button and
`toyota_na.poll_vehicle` count, so an automation that polls when you get home
pushes the next scheduled poll back rather than being followed by a second wake
minutes later. With nothing else polling, it behaves exactly like a plain
interval. Each vehicle on the account is tracked separately.

The poll is the one that matters. At the 2-hour default that is about twelve
wakes a day. While the vehicle is charging or running, the DC-DC converter
maintains the 12V and a wake costs effectively nothing — the risk window is a
vehicle parked and unplugged for days at a stretch, which is exactly when a fixed
2-hour cycle is least useful and most harmful. Solterras in particular have a
documented history of 12V complaints.

Turning the poll off does not mean losing data. The Refresh side keeps working,
21MM+ vehicles push updates over a WebSocket when the engine is switched off, and
you can wake the vehicle on your own terms:

```yaml
# Wake the vehicle when you get home, to see whether it got plugged in
triggers:
  - trigger: zone
    entity_id: person.you
    zone: zone.home
    event: enter
actions:
  - action: toyota_na.poll_vehicle
    data:
      vehicle: <device id>
```

`sensor.<your_car>_last_updated` carries the timestamp inside the vehicle's
telemetry record, so it is the right thing to test against for "poll only if
nothing has come in lately". It does not move when only the charging data
changes — see ["Last updated" looks out of
date](#last-updated-looks-out-of-date):

```yaml
conditions:
  - condition: template
    value_template: >
      {{ now() - states('sensor.solterra_last_updated') | as_datetime
         > timedelta(hours=24) }}
```

Both controls exist as buttons and as services (`toyota_na.refresh` and
`toyota_na.poll_vehicle`). Home Assistant's built-in
`homeassistant.update_entity` on any of the vehicle's entities is equivalent to
Refresh.

Two further reductions are still open:
[skipping the wake while the vehicle is plugged in, and trimming what each wake
sends](https://github.com/bhaggs/ha-toyota-na/issues/2).

## Troubleshooting

### Debug logging

Settings → Devices & Services → **Subaru / Toyota (North America)** → the
three-dot menu → **Enable debug logging**. Reproduce the problem, then **Disable
debug logging**, and the browser downloads the log. Or in `configuration.yaml`:

```yaml
logger:
  logs:
    custom_components.toyota_na: debug
```

Gateway failures log method, URL, status, and a truncated body. Full response
bodies are never logged at any level — they contain VIN, precise location, and
account details.

### Nothing is updating on its own

The integration states its schedule once per load, at info level, so this is
visible without enabling debug:

```
Refreshing from Subaru every 0:10:00; polling the vehicle every 2:00:00
Refreshing from Subaru only on request; polling the vehicle only on request
```

A vehicle poll that actually ran also logs at info:

```
Polling 2024 Solterra for fresh state
```

If the schedule line says `only on request`, the interval is set to 0 — see
[Polling and the 12V battery](#polling-and-the-12v-battery).

There is a **second, easily-missed off switch**: Home Assistant's own *Enable
polling for updates*, under the entry's three-dot menu → **System options**. It
silently overrides the refresh interval. When it is off and an interval is set,
you will see:

```
Refreshing is set to every 0:10:00, but Home Assistant's own "Enable polling
for updates" option is off for this entry, so no scheduled refresh will happen.
```

With debug on, you also get a line per cloud read (`Updating vehicle status`)
and the reason a scheduled poll was skipped (`Skipping scheduled poll; last one
was N minutes ago` — the guard that stops a restart loop becoming a wake loop).

### "Last updated" looks out of date

`Last updated` is not "when anything last changed". It is the `lastTimestamp`
field inside the vehicle's **telemetry** record, and the vehicle sends several
independent records that refresh at different moments:

| What you see | Comes from | Moves when |
|---|---|---|
| **Last updated**, odometer, trips, location | telemetry | the vehicle uploads new telemetry |
| **Charging last updated**, battery level, charging plug and connector, charging time | electric status | the vehicle reports a charging change |
| Doors, locks, windows, hood, hatch | remote status | the vehicle reports an opening change |

So a charge finishing can move the battery level while **Last updated** stays
where it was — the charge updated the electric record, not telemetry. Nothing is
out of sync; those are simply different records. **Charging last updated** is
the electric record's own time, so it shows when the battery and charging
readings were taken.

The same explains a poll that appears to update only some values. **Poll
vehicle** asks the vehicle to upload, which moves telemetry and so **Last
updated**, but the electric data is fetched by a separate request with its own
rate limit. With debug logging on, a throttled one reads:

```
API error: POST .../v2/electric/realtime-status -> 429 Too Many Requests | Rate limit exceeded
Electric realtime status failed: 429, message='Too Many Requests'
```

The poll still worked. The EV values simply wait for an ordinary refresh to
bring whatever the servers hold.

### Setup fails, or no vehicles appear

`scripts/validate_brand.py` exercises login and vehicle discovery with no Home
Assistant involved:

```bash
pip install aiohttp pyjwt
python scripts/validate_brand.py --brand S --username you@example.com
```

It prints masked VINs and counts only — never response bodies — so its output is
safe to paste into an issue.

`--matrix` probes every header and bootstrap permutation on a single login, which
matters because each login costs a one-time code. `--no-appbrand`,
`--no-brand-id`, `--no-bootstrap`, and `--user-agent` isolate individual
requirements if the backend shifts.

A successful login with an empty vehicle list almost always means a missing
`X-APPBRAND` header or a skipped account bootstrap.

### Identifying unknown commands

The gateway's command vocabulary is undocumented and differs between brands. To
test a candidate:

**Developer Tools → Actions → *Send raw command (advanced)***

An unrecognised command returns HTTP 400 and surfaces as an error in the UI. Be
deliberate about what you send — the vocabulary includes things like
`power-window-open`.

### Entity IDs and Sensor Names

Sensor naming and entity ID definition were modernized to conform to Home Assistant's current best practices. As such, Home Assistant will dynamically generate entity IDs in the following structure: **area + device + entity**, resulting in an ID like `binary_sensor.garage_2026_solterra_charging`.

This format structure can be changed by going to **Settings → System → Entity ID format**. Note, that this is a system-wide setting rather than a per-integration one.

## Why this works at all

SubaruConnect is not a separate service. It is the same Toyota `ctpa-oneapi`
gateway the Toyota app talks to, reached through a different login tenant and a
few brand-scoped request headers — Subaru's connected-services platform is
supplied by Toyota.

So Subaru support here is *parity through a shared backend*, not a separate
implementation. Whatever works for a Toyota EV works the same way for a Solterra, Trailseeker, or Uncharted.

Everything that differs lives in one file,
[`oneapi/brands.py`](custom_components/toyota_na/oneapi/brands.py):

| | Subaru | Toyota |
|---|---|---|
| Login tenant | `login.subarudriverslogin.com` | `login.toyotadriverslogin.com` |
| `X-BRAND` / `X-APPBRAND` / `X-Brand-Id` | `S` | `T` |
| User-Agent | `SubaruConnect` | `ToyotaOneApp` |
| `GET v4/account` retry on empty discovery | yes | no |

The OAuth realm, client ID, API keys, gateway host, GraphQL endpoint, and every
endpoint path are identical across brands.

`X-APPBRAND` is the one that matters: without it, login still succeeds but
`v2/vehicle/guid` returns an empty list. Why each of the others is sent, and what
was measured versus assumed, is documented in the code.

## Toyota vehicles

Still supported but changes made as part of this fork have **not** been tested on Toyota vehicles.

A Toyota and a Subaru account can run side by side in one Home Assistant
instance. Brand is fixed when the client is constructed and each config entry
holds its own tokens, so the two never share auth state, even with the same email
address on both.

## Credits

[@widewing](https://github.com/widewing) and
[@vanstinator](https://github.com/vanstinator) for
[ha-toyota-na](https://github.com/widewing/ha-toyota-na), which this is built on.

[@DurgNomis-drol](https://github.com/DurgNomis-drol) for the original
[Toyota integration](https://github.com/DurgNomis-drol/ha_toyota) and the
[discussion](https://github.com/DurgNomis-drol/mytoyota/issues/7) that started
it.

[@visualage](https://github.com/visualage) for working out headless
authentication.

Subaru support rests on APK reverse-engineering done independently by
[@adepssimius](https://github.com/adepssimius) and
[@keithnet](https://github.com/keithnet).

Developed with AI coding agents under the direction and review of
[@bhaggs](https://github.com/bhaggs).
