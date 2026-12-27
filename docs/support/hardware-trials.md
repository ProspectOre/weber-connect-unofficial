# Help test Weber Connect Unofficial

A report about one model and firmware helps us document what works and narrow
down failures. A normal cook or probe session is enough to contribute. See the
[release channels](../../README.md#choose-a-release) and
[hardware results](../product-compatibility.md).

## Install or roll back

- Keep your existing Home Assistant entry and named entities. Test the latest
  stable release, unless the README lists an open beta. Make a Home Assistant
  backup before updating.
- To try an open beta, go to **Weber Connect Unofficial → Redownload** in HACS, turn
  on **Show beta versions**, and choose the current beta from
  [GitHub Releases](https://github.com/ProspectOre/weber-connect-unofficial/releases).
- Restart Home Assistant and confirm the installed `integration_version` in
  **Settings → Devices & services → Weber Connect → Download diagnostics**.
- To roll back, return to **Redownload**, select the version you had before, and
  restart Home Assistant. From stable 3.3.0, that is usually
  [3.2.2](https://github.com/ProspectOre/weber-connect-unofficial/releases/tag/v3.2.2).
  Keep entries that already worked on it. A device set up with support added in
  the newer version may need that version to load.

If your controller is missing from the setup list, choose **Check a nearby
Bluetooth device** and select your own controller. Home Assistant checks its
Bluetooth services before asking you to pair. If setup stops at the
compatibility screen, share the reviewed support report and the controller
model and firmware.

## What helps most

| Device | Useful check | Where to report |
| --- | --- | --- |
| EP-series WiFi Thermometer, SKU 4553721 | RC14 pairing, live readings, and restart recovery passed on USB with firmware 1.4.5_200. Keep a working entry. If you are already setting up over ESPHome, share whether approval, setup, and fresh readings work. | [#59](https://github.com/ProspectOre/weber-connect-unofficial/issues/59) |
| Searwood 600, new setup | Try discovery first. If the controller is missing, choose **Check a nearby Bluetooth device**. Report the last setup step reached and share the reviewed support report if setup stops. | [#104](https://github.com/ProspectOre/weber-connect-unofficial/issues/104) |
| Searwood 600, existing entry | Check whether HA reconnects at power-up and updates grill and probe temperatures during a normal cook with the Weber app open. | [#96](https://github.com/ProspectOre/weber-connect-unofficial/issues/96) |
| SmokeFire EX4 Gen 2 | During a normal cook on 3.3.0, watch for fuel going unknown while temperatures still update, false idle, or connection gaps. | [#71](https://github.com/ProspectOre/weber-connect-unofficial/pull/71) |
| Genesis with built-in controller | For a setup retry on 3.3.0, report the model and firmware, whether the approval prompt appeared, and the last step reached. | [#65](https://github.com/ProspectOre/weber-connect-unofficial/issues/65) |
| Connect Smart Grilling Hub or another model | Check fresh readings, app coexistence, and recovery after restart. If you run it for an hour, include the runtime and longest gap you observed. | [Compatibility form](https://github.com/ProspectOre/weber-connect-unofficial/issues/new?template=compatibility_report.yml) |

## What to include

- Exact model and generation, firmware, integration and Home Assistant
  versions, HA install type, local Bluetooth adapter or ESPHome proxy/version,
  and Weber app platform/version when relevant. Mark unavailable details unknown.
- The steps you tried and what you saw. For setup, record discovery, physical
  approval, cloud association, and the first changing reading. For an existing
  entry, record whether reload or restart preserves entity IDs and fresh
  readings. For a gap, record start and recovery times with time zone, whether
  the Weber app still updated, and whether HA recovered on its own.
- For a pairing failure, use **Get help / report a problem**. For a telemetry
  problem, use **Download diagnostics** while the problem is visible, if
  practical, and again after recovery. Review attachments for credentials,
  QR codes, addresses, IDs, and other personal details before posting. Keep
  raw packets private.

Post in the existing thread for your model or symptom, or open a
[bug report](https://github.com/ProspectOre/weber-connect-unofficial/issues/new?template=bug_report.yml).
Label each stage you report as passed, failed, not tested, or not applicable.
For probe-slot tests, report the physical slots you actually used. Operate the
grill yourself and leave a working pairing in place. The integration
only reads unless you allow controls in its settings.
From 3.4.0 the optional grill controls can change the temperature of a cook, switch the
light and shut the grill down. A separate override can change or turn off a lit burner.
None of them has been tested on a real grill, so leave them off unless you are standing
at the grill and have read the [control limits](../adr/0004-cook-control-boundary.md).
Nothing can light the grill, change its mode, start a guided cook or set up Wi-Fi.
Stop the trial if the grill behaves unexpectedly
or you are unsure how to operate it safely. Direct portable Bluetooth probe
setup remains blocked until peer authentication is verified.

## EP-series WiFi Thermometer approval observation

For WiFi Thermometer SKU 4553721 with firmware 1.4.5_200, two RC14 testers
confirmed local-adapter pairing. One ASUS USB-BT500 setup completed with the
probe connected, delivered changing readings, and resumed readings after a Home
Assistant restart. [First RC14 result](https://github.com/ProspectOre/weber-connect-unofficial/issues/59#issuecomment-7212078167)

A second tester saw three dashes after selecting Submit. Leaving the device
untouched led to an `APP` display and a failed setup. On the next attempt, one
press of the power button while the three dashes were displayed completed
pairing. The internal grill thermometer was disconnected during setup, and
readings resumed after the WiFi Thermometer was returned to the grill. The
second tester has not yet reported a restart test. [Second RC14 result](https://github.com/ProspectOre/weber-connect-unofficial/issues/59#issuecomment-7241653350)

These observations support the power-button instruction only when an EP-series
WiFi Thermometer shows three dashes. They do not establish approval behavior
for other thermometer models or controller families.

## Pulse and iGrill

Setup recognizes the model numbers of the Pulse 1000 and Pulse 2000 and pairs
them the same way as the Connect Hub, but no one has reported trying it on a
real Pulse. If you have one, try setup and report the result, even if the grill
isn't found. iGrill thermometers use their own Bluetooth protocol and are not
supported.

For an iGrill, or a Pulse that doesn't work here, check the separate ESPHome
component's supported-model list and sensor examples. Its maintainers record
results by model. [ESPHome iGrill and Pulse support](https://github.com/bendikwa/esphome-igrill#supported-devices)
