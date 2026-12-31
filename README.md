# Weber Connect Unofficial

Native Home Assistant support for the Weber Connect Smart Grilling Hub and
compatible built-in Weber Connect controllers. This project is independent of Weber.

The integration uses Bluetooth for one physically confirmed setup and an
authenticated Weber Cloud companion for ongoing temperatures and status. The
Weber app can continue using Bluetooth after setup. No Weber account password,
phone secret, MQTT broker or packet capture is required.

## Choose a release

| Channel | Use it for | What's available |
| --- | --- | --- |
| [Stable 3.3.0](https://github.com/ProspectOre/weber-connect-unofficial/releases/tag/v3.3.0) | Everyday use | Physically approved Bluetooth setup and read-only Weber Cloud readings on supported controllers. The original Smart Grilling Hub is the main supported device. |
| [Beta 3.4.0b13](https://github.com/ProspectOre/weber-connect-unofficial/releases/tag/v3.4.0b13) | Trying the first controls and steadier pairing | Adds timers, probe targets and grill controls that you allow in the integration's settings. It stays read-only until you do. No control has been tested on a real grill. |

The release checks for 3.3.0, the control tests for 3.4.0rc1 and a pairing test for
3.4.0b2 ran on the original Smart Grilling Hub. 3.4.0b8 ran on one too: timers worked,
but 3 of 10 probe targets did not start. On 3.4.0b9 timers worked and 19 of 20 probe targets
were confirmed, but the Hub took no commands for minutes at a time. 3.4.0b10 checks for
that before it changes a timer, probe target, setting or light, but not before grill, burner and
shutdown commands. The check can miss a Hub that takes no commands. On 3.4.0b10 timers worked and all
30 probe targets were confirmed. On 3.4.0b11 the check wrongly refused 4 changes. 3.4.0b13
passes that scenario in simulation and has not run on a real Hub. Earlier unpublished
[b12 builds failed on a Hub](docs/validation/3.4.0b12-hub-tests.md). After an error, check the device
before trying again. The [3.4.0b14 candidate](docs/validation/3.4.0b14-readiness.md)
changes how Home Assistant checks a running probe and schedules reads. The first b14 trial
[passed all 62 timer and probe actions on one Hub with a wired probe](docs/validation/3.4.0b14-hub-tests.md).
A second trial stopped at action 29 after removing the old target. The fix for elapsed
time advancing on a probe without a target has only been tested in simulation. See
[all published releases](https://github.com/ProspectOre/weber-connect-unofficial/releases)
and the [tested models and firmware](https://github.com/ProspectOre/weber-connect-unofficial/blob/main/docs/product-compatibility.md).

## Requirements

Home Assistant 2026.7.0 or newer, HACS, internet access and a hub already online
through Wi-Fi/Weber Cloud are required. Setup needs a connectable HA Bluetooth
adapter or an in-range active ESPHome proxy with `bluetooth_proxy.active` enabled
and a free connection slot. No proxy credentials are entered in this integration.

## Install

Install Weber Connect Unofficial through HACS:

[![Open your Home Assistant instance and open this repository in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=ProspectOre&repository=weber-connect-unofficial&category=integration)

1. Select the button above to open this repository in HACS, then choose
   **Download**. If HACS cannot find the repository, use the manual fallback below.
2. Restart Home Assistant when HACS prompts you.
3. Open **Settings → Devices & services**. Select the discovered Weber
   controller, or choose **Add integration → Weber Connect Unofficial**.
4. Connect the hub to Wi-Fi and make sure Home Assistant has internet access.
   On the standalone Hub, check that the Wi-Fi light is solid. Home Assistant
   will verify the cloud connection after you approve pairing.
5. Fully close the Weber app and turn off Bluetooth on each phone or tablet
   that uses the hub so it is free to pair with Home Assistant.
6. Wake the hub and continue setup. Approval happens on the physical hub, not
   in the Weber app. On a standalone Smart Grilling Hub, wait for all four
   probe indicators to light, then press down once on the top/display within
   60 seconds. If this is an EP-series WiFi Thermometer and its display shows
   three dashes, press the power button once. This was confirmed on SKU 4553721
   with firmware 1.4.5_200. For other grill controllers, use the dial or
   confirmation control when prompted.
7. Home Assistant checks Weber Cloud for up to five minutes. After setup
   completes, turn Bluetooth back on and reopen the Weber app.

### Manual HACS fallback

If HACS cannot find the repository,
add `https://github.com/ProspectOre/weber-connect-unofficial` under **HACS →
Integrations → ⋮ → Custom repositories**, category **Integration**, then download
and restart Home Assistant.

## Updates and recovery

Keep existing integration entries and entities when updating. After a download,
restart Home Assistant and check the integration version in **Download diagnostics**.
If a private companion credential needs replacement, use the integration's
**Reconfigure** or reauthentication flow for the same hub. This preserves entity
identities and automation references. Pairing approval happens on the physical hub.

## Scope and support

Sensors expose reported grill/probe temperatures, supported status, connection
health and last-update context. Cloud telemetry needs internet access and the
hub's Wi-Fi/cloud connection. An offline hub or an unplugged probe can legitimately
show unknown readings. Local telemetry without authenticated peer setup is disabled.

From 3.4.0b5 an **Alert** event fires when the device reports that a probe is
disconnected, a cook or timer is finished, the grill has reached its temperature or there
is a device error. An error comes as a number, because the device sends no explanation.
Devices that use a message version before 10 send alerts in a form Home Assistant doesn't
read, so the event never fires for them. Don't rely on it for safety: alerts have not
been seen from a real device yet, and one sent while the connection is down is missed.

Also from 3.4.0b5, a device that reports them gets **Heating status**, **Cleaning time
remaining**, **Hardware problem** and **Firmware update**. They have never been tested on a
real grill. A hardware problem lists numbers, because the device sends no explanation.

Through 3.3.0 the integration only reads. From 3.4.0 it still only reads until you allow
more under **Controls** in its settings:

- **Read-only** is the default, also when you upgrade from 3.3.0 or earlier. Nothing is sent.
- **Controls** adds probe targets, timers, the device's own name and its display. Never
  tested on a real grill.
- **Controls and grill** adds the light, the temperature during a cook, and shutdown.
- **Extreme override** changes or turns off a burner that is already lit.

Grill and burner controls have never been tested on a real grill. Read the warnings, stay
at the grill, and don't use them in automations. Temperature, shutdown and burner changes
need a second press to confirm. That stops a slip, but not an automation, which can do
both steps. Grill, burner and
display content controls appear only if your device says it supports them.
Home Assistant reports success only when the device shows the change. The light is the
exception, because no device reports whether it is on. If it says a change
was not confirmed, check the device before you try again. The integration can't light a
grill, start a cook, change its mode or set up Wi-Fi.

Direct Bluetooth telemetry from portable probes
remains disabled. See [architecture](ARCHITECTURE.md) and [security](SECURITY.md) for
the integration's data and control boundaries.

## Help test or report a problem

Keep your working entry. During normal use, note whether readings change,
reconnect on their own, and return after a Home Assistant restart. Share the
exact grill or thermometer model, firmware, integration and Home Assistant
versions, and Bluetooth adapter or proxy. Successful and partial results help.

If setup fails, choose **Get help / report a problem** and note the last step
that worked. For a reading gap, note the time and time zone, whether the Weber
app still had fresh readings, and whether Home Assistant recovered on its own.
Review diagnostics before sharing and remove private details.

See [how to install or roll back a release, what to check on your model, and where to post](https://github.com/ProspectOre/weber-connect-unofficial/blob/main/docs/support/hardware-trials.md).

## Privacy and removal

Generated companion credentials stay in Home Assistant. You choose whether to
share a support report.
Remove the integration entry under Devices & services, then remove it in HACS
and restart HA. This removes its entities; it does not reset the Weber app.

Weber may retain an unused server-side companion record after cancellation or
removal. Registration precedes physical approval, and no supported revocation
endpoint is available; removing the entry deletes its local credential only.
