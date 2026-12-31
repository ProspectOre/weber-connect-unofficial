# Changelog

## 3.4.0b14 — Delayed Hub replies

On one Connect Hub with a wired probe, [all 62 timer and probe actions passed](docs/validation/3.4.0b14-hub-tests.md).
All 30 target readbacks matched. A probe can keep counting elapsed time after
its old target is removed. Home Assistant now accepts that progress when both
reports show zero time remaining. The replacement that stopped on the previous
test build succeeded in 2.023 seconds.

A slow or silent Hub can still miss a deadline. Check the device before trying
again after an error. Wireless probes and grill controls still need hardware testing.

- A probe can warm or cool while Home Assistant waits to change or clear its target.
  Home Assistant checks the latest reading and stops if the probe has already reached
  the requested target or if the reports disagree about the target, session or state.
  Ambient, case and segment temperatures and the battery percentage on the same
  wireless probe can change too.
  A first complete time estimate or a matching reply that supplies a missing target
  no longer causes a false conflict. When readings agree that a probe is missing or
  already at the requested temperature, Home Assistant gives that reason for refusing.
- If a wireless probe disappears during a clear, Home Assistant stops the change
  and keeps the connection open. You can still clear a manual target when the
  Hub consistently reports the same probe and plan without a temperature.
- If a setting changes while Home Assistant waits to send, it checks the latest reported
  value before deciding whether to write. Unrelated status updates leave that value intact.
- When a device answers only cook reads, Home Assistant keeps asking for readings
  without waiting for a settings reply. Previously a responsive device could appear
  offline between polls. Home Assistant still checks for settings in the background.
- Slow connections share time between cook, settings, capability and probe target reads.
  A burst of cook reports can no longer crowd out a settings retry or cancel a needed read
  just because it contains several snapshots. If the Hub slows down again, polling
  slows with it. On a silent connection, Home Assistant tries one read at a time.
  This can delay the first reading while it waits for earlier replies.
- After a slowdown, Home Assistant resumes more frequent polling as the Hub recovers.
  A matching probe reply between temperature readings keeps a responsive Hub available
  without making an old temperature reading look new.
- Home Assistant gives the Hub up to 15 seconds to report storing a plan before
  starting it. It then checks the running plan and reads back the target value within
  the confirmation window. A late response can still leave the result uncertain.

The request check still stops at 25 seconds. Commands go out once. Checks before changing
grill temperature, changing a burner or shutting down are unchanged.

## 3.4.0b13 — Ready for Home Assistant 2027.1

Grill and burner controls have still never been tried on a real grill. Stay beside it.

**Known problem**

- Changing a timer or probe target can still fail while a Hub is answering. Home Assistant may
  refuse the change, or report a target as not changed when it was. On 3.4.0b11 a real Hub had 4 of
  36 changes refused. Later unpublished test builds, which included this version's extra status
  reports, still failed on a real Hub. After an error, check the device before you try again.
  This version has been tested only in simulation.

**What works differently**

- When readings arrive quickly but the expected answer to a check is missing, Home Assistant can now
  ask for a limited number of extra status reports. It backs off on slower devices. The check still
  stops at 25 seconds, and a status report alone cannot pass it. The checks before changing the grill
  temperature or a burner, or shutting down, are unchanged. No command is retried.
- The integration now tells Home Assistant that it uses Bluetooth and the cloud, so the Marketplace
  can filter on that.

**Fixed**

- **Download diagnostics** could include a hub's name if Weber had rejected that hub's credentials.
  The file now leaves it out. After a restart, the message to pair the hub again returns once Weber
  rejects the connection again, instead of straight away. If you shared such a file, check it for
  the name.

The tests pass on Home Assistant 2027.1.0b0. There is no 3.4.0b12: that number was used for test
builds that were never published.

## 3.4.0b11 — More time for a Hub that answers late

Grill and burner controls have still never been tried on a real grill. Stay beside it.

**What works differently**

- Before a timer, probe target, setting or light change, the device now has 25 seconds to answer
  instead of 15, so Home Assistant can ask three times instead of twice. A real Hub often answered
  only once the next message reached it. No change was refused wrongly on 3.4.0b10, but two came
  close. If a device takes no commands, the message now comes after 25 seconds. The longer time has
  been tested only in simulation.

## 3.4.0b10 — When a device stops taking commands

Grill and burner controls have still never been tried on a real grill. Stay beside it.

**What works differently**

- A Hub can go on sending readings for minutes while it takes no commands. Home Assistant now checks
  that the device answers before it changes a timer, probe target, setting or light. If there is no
  answer within 15 seconds, it sends nothing and says so. This has been tested only in simulation.
- Grill temperature, burner and shutdown commands skip this check. As before, they still need a new
  report from the grill first, and nothing is sent without one. Read the message each time, and use
  the grill's own controls if a command was not sent or not confirmed.
- If a device reports for an hour in total without answering twice in a row, Home Assistant stops
  waiting for an answer and sends changes again, until it does.

**Fixed**

- A probe target is confirmed as soon as the Hub shows it, instead of at the next report. On a real
  Hub that report took another 6 to 9 seconds.

## 3.4.0b9 — Probe targets that start, controls after a restart and pairing

Grill and burner controls have still never been tried on a real grill. Stay beside it.

**What works differently**

- If a grill lists a burner without any levels, the other burners can now be changed while that
  one is off. While it is lit, every burner change is refused, because its level is unknown.
- When Bluetooth or Weber cloud can't be reached, the message says what to try and no longer shows
  the names of your adapters or proxies, or text from the network.

**Fixed**

- The Hub sometimes stored a probe target without starting it, because the start was sent too soon.
  Home Assistant now waits until the Hub has stored the target, so setting one can take a few
  seconds longer. This has been tested only in simulation so far.
- Light, shutdown, grill and burner controls come back after a grill restarts, however many replies
  are lost. Until the grill says what it supports, they stay unavailable.
- Thousands of alerts within a minute no longer slow Home Assistant.
- A device that goes back to the older kind of firmware report no longer keeps its earlier status.
- One unreadable reply no longer ends pairing early.

## 3.4.0b8 — Starts again on Home Assistant 2026.11 and later

Update if you run 3.4.0b7. Grill and burner controls have still never been tried on a real grill.
Stay beside it.

**Fixed**

- On Home Assistant 2026.11 and later, 3.4.0b7 could fail to start after an update or a restart if
  controls were turned on, which left every Weber entity unavailable. It starts again, and the
  timer lengths you set in an earlier beta are kept. You don't need to set anything up again.

## 3.4.0b7 — Pairing, timer and display fixes

Grill and burner controls have still never been tried on a real grill. Stay beside it.

**What works differently**

- Probe serial numbers are no longer shown in the battery sensor's details. A template or
  dashboard that reads `serial_number` there needs a change.
- A device name that starts or ends with a space is refused, where the space used to be removed.

**Fixed**

- A timer keeps the length you chose after a restart, even if its length entity is disabled.
  Lengths you have already set are kept.
- On grills that pair with their own controller, the 60 seconds to approve start once the request
  has been sent.
- Pairing uses only message versions that Home Assistant supports, and can step down further to
  reach an older device.
- A temperature unit or display setting that Home Assistant does not recognize shows as unknown,
  and is not changed.
- An earlier update's version and progress no longer appear on a new one.
- A damaged cleaning report no longer shows a time.
- When pairing stops, the message tells you to select **Retry pairing**.
- A name that cannot be used gets a clearer message, and nicknames for probes 5 to 16 have labels.

## 3.4.0b6 — Stricter checks before a change is sent

Grill and burner controls have still never been tried on a real grill. Stay beside it.

**What works differently**

- One change runs at a time. A second one is refused straight away and says nothing was sent,
  where it used to wait. In an automation, let each change finish before the next. Do not set two
  targets in one action.
- If you replace a chosen grill temperature or burner level with a different one, wait two seconds
  before you confirm it.
- Reconnecting, or the grill stopping, clears a temperature or burner level that was waiting to be
  confirmed. Choose it again.
- Burner controls appear only if the grill lists all its burners, and every report must match that list.
- A grill temperature or burner change is refused if the grill answers too slowly. Use the
  grill's own controls then.
- Shutdown is offered only in a cooking mode, not while cleaning.

**Fixed**

- Each change is checked again, against the newest reports, at the moment it is sent. Lowering what
  Home Assistant may change applies at once.
- A probe target or timer counts as confirmed only from a later, complete report.
- Settings and probe targets update as soon as the device answers.
- A stopped grill no longer shows a target, a heating status or cooking because of a kitchen timer.
- Alerts need a complete message.

## 3.4.0b5 — Closer to the Weber app

3.4.0b4 with the places where it read or answered a device differently from the Weber app put
right. The commands that change a device are the same. **It has only been tested in simulation.**

- The grill temperature is now the one the grill shows on its own display, in the display's
  unit. Before, it could be the raw sensor reading, which can differ from the display.
- The target temperature clears when the grill reports that it isn't cooking.
- A request the device refuses while it is busy, starting or shutting down no longer changes
  the connection or the readings.
- If a device asks for an older message version, Home Assistant switches to it at once, on
  the same connection. Pairing does the same. Before, pairing tried only one version lower,
  so a controller two or more versions behind could not be paired.
- An error during pairing no longer ends the wait for your approval, unless no message
  version is shared.
- A new **Alert** event tells automations when a probe is disconnected, a cook or timer is
  finished, the grill reaches its temperature or the device reports an error. It relies on
  the device sending the alert, and no real Hub or grill has been seen sending one yet.
  Devices that use a message version before 10 never fire it.
- New readings for devices that report them: whether the grill is heating, cooling or at
  temperature, the time left in a cleaning, hardware problems and the firmware update
  status. **None of these has been tested on a real grill.** If you have one, please report
  what they show next to the Weber app.
- Pizza and Cleaning now show as cook modes. Pizza counts as cooking and Cleaning doesn't.
- Long names and other long values from a device no longer hide the values after them.

## 3.4.0b4 — Probe targets that stay visible

3.4.0b3 with a new way of reading probe targets, for targets that never appeared or went
missing. **It has only been tested in simulation.**

- Home Assistant now keeps a target for the whole cook, as the Weber app does, and checks it
  again every minute. Before, it forgot the target after a minute without an answer.
- If the device refuses, or its answer is lost or can't be read, a target already showing
  stays. Home Assistant asks again after 30 seconds, slowing to every five minutes. Before,
  one refusal turned all targets off until the integration was reloaded.
- A refused target request no longer drops the connection.
- Home Assistant now accepts the same answers as the Weber app, including from devices
  that leave out the program ID or use a newer message version.
- A finished cook keeps showing its target, as in the Weber app.
- Diagnostics count what happened to the target requests and give the last refusal's reason.

A Searwood owner saw no probe targets on 3.3.0rc13. A request refused while the grill was
starting up fits their report, but it isn't confirmed.

## 3.4.0b3 — Clearer controls

3.4.0b2 with controls that are easier to read and tell apart. What is sent to your device
has not changed. **No control has been tested on a real grill.**

- Burner controls now start with the burner's number, such as "Burner 1: choose level".
  Before, a phone cut the name off before the number, so the burners looked alike.
- "Shutdown 1: prepare" is now a switch. It is on while you can confirm the shutdown, and
  turns off after one minute. You can also turn it off to change your mind.
- Setting and starting now come before clearing and stopping. "Cancel timer 1" is now
  "Timer 1: stop".
- A probe's nickname now shows on its target controls too.
- The button on each warning now says what it allows.

Entity IDs you already have stay the same, except that "Shutdown 1: prepare" changes from a
button to a switch. If a dashboard uses it, choose the new one there.

## 3.4.0b2 — Steadier pairing

3.4.0rc1 plus a fix for pairing when the Bluetooth connection drops. Normal pairing
passed on a real Connect Hub. A dropped connection has only been tested in simulation.

If you installed 3.4.0rc1, HACS won't offer you this version, because it sorts "b" below
"rc". Choose 3.4.0b2 by hand in HACS once.

- If the connection drops before the device is asked for approval, setup reconnects
  by itself.
- If it drops after that, setup stops at once and says the device disconnected. Before,
  it could wait out the full minute or say the Bluetooth services had changed.
- If it drops just after you approve, setup keeps the approval and goes on to the
  Weber Cloud check.
- Setup now says to be at the device before you start, because you have 60 seconds
  to approve.

## 3.4.0rc1 — Optional controls

Home Assistant still only reads unless you allow more. Open the integration's settings
and look under **Controls**. You can go back to read-only at any time.

- **Controls:** set or clear a probe target, start or cancel a timer, and change the
  device's own name, display unit and what its display shows. Only timer 1 is turned
  on by default. Never tested on a real grill.
- **Controls and grill:** switch the light, change the temperature during a cook, and
  shut the grill down. A new temperature and a shutdown need a second press to confirm.
  **Never tested on a real grill.**
- **Extreme override:** change the level of a burner that is already lit, or turn one
  off. This changes the flow of gas and has **never been tested on a real grill**. Stand
  at the grill whenever you use it. Every change needs a second press to confirm.
- Grill, burner and display content controls appear only if your device says it supports
  them. Nothing here can light a grill.
- Home Assistant reports success only when the device shows the change. The light is the
  exception, because no device reports whether it is on. If it says a
  change was not confirmed, check the device before you try again.
- A probe target must be above the probe's temperature, because a Hub drops a lower one.
- New sensors show the level of each burner that reports one.
- You can clear a probe nickname again.

## 3.3.0

3.3.0rc18 plus better recovery from cloud and pairing errors. The release checks
ran on the original Connect Smart Grilling Hub. See the
[results](docs/validation/3.3.0-readiness.md) and the [tested models](docs/product-compatibility.md).

Changes since 3.2.2:

- **Check your automations.** Time remaining and elapsed for probes, cooks and
  timers were 1,000 times too high. They are now correct, so remove any
  adjustment you made for the old values.
- Support setup over the newer Bluetooth pairing used by some controllers, and
  find controllers that advertise only a name. **Check a nearby Bluetooth
  device** can test one that is missing from the list. Setup on a Genesis grill
  is not confirmed yet.
- Pairing waits longer for the hub to appear and for its Bluetooth services, and
  its support report shows where setup stopped.
- Show the active probe target, including low and high limits for a range.
- When a hub goes quiet, clear its readings after 30 seconds, keep one connection
  open and recover without a reload. The hub can still go quiet for minutes at a
  time. In the one case checked on the Connect Smart Grilling Hub, the Weber app
  lost it too. On a SmokeFire, a tester's app kept updating during gaps on an
  earlier beta. The causes are not known.
- Recover better from cloud errors. One bad message no longer closes the
  connection, a refused sign-in token is replaced once before you are asked to
  pair again, and when no connection can be opened, it tries again at least every
  10 seconds.
- On controllers with the newer Bluetooth pairing, repeat an unanswered greeting
  up to three times, and say so when the controller needs pairing again. The
  Connect Smart Grilling Hub does not use this pairing, so this has been tested
  only in simulation.
- Turn the **Last successful update** sensor off by default on new entries, because
  it filled the device's Activity list. Existing entries keep their setting. To
  stop the entries there, open the sensor's settings and turn off **Enabled**.

The beta entries below have the details.

## 3.3.0rc18 — Quieter Activity and calmer cloud recovery

- Keep one cloud connection open when a hub goes quiet, and replace it only when
  the connection itself fails or its sign-in is about to expire. Requests stay
  at the normal rate, and cook status is requested only when a report is late.
- Show time remaining and elapsed for probes, cooks and timers in seconds. They
  were 1,000 times too high, because controllers send milliseconds. Adjust any
  automation that allowed for the old values.
- Wait up to 15 seconds for the hub to appear before pairing reports that it is
  unreachable. This helps just after you close the Weber app or turn off a
  phone's Bluetooth.
- When Home Assistant's own Bluetooth adapter says the hub's services are ready
  but the list is empty or incomplete, wait up to 3 seconds on the same
  connection for the rest before reconnecting. The pairing report, and the
  device's diagnostics until Home Assistant restarts, now show how many services
  arrived, how long they took and what was missing.
- Turn the **Last successful update** sensor off by default on new entries.
  Home Assistant ignores a logbook exclusion for the live Activity list on a
  device page, so the sensor added an entry with every report. Existing entries
  keep their current setting. To stop the entries there, open the sensor's
  settings and turn off **Enabled**. **Reading status** still shows whether
  readings are arriving, and other sensors still give the last update time
  during an interruption.

## 3.3.0rc17 — Bluetooth discovery, pairing and cooking status

- Correct the Wi-Fi setup and recovery instructions for the Samsung app, which
  can hide the probe when Bluetooth is off. HA verifies the cloud connection
  after physical approval.
- Use the message version saved during pairing for cloud status and capability
  reads. Older entries without a supported version keep the version 10 default.
  If the paired version is rejected or yields no cook report during initial
  reads, the next scheduled connection tries version 10. A version-11
  controller can also fall back after an asynchronous cook report precedes
  a rejection. An ambiguous error during an optional probe-program read
  preserves the status version.
- Clear live temperatures when the last cook report reaches 30 seconds of age.
  An exact repeat with the same sequence, boot count and positive uptime cannot
  refresh the reading. If the appliance reports Wi-Fi and cloud connected
  while cook reports are missing, retry just the cook-status read. A quiet
  socket can still be replaced within the same deadline. Diagnostics include
  the relay state at connection and the messages received during timeouts.
  If the replacement receives no frames or sees the appliance rejoin the
  cloud, allow one paced reconnect inside the original freshness deadline
  when enough time remains.
  After reconnecting, keep listening for the Hub's next regular report.
  A poll immediately after a fresh report no longer triggers a renewal
  before the normal reporting interval has elapsed.
- Keep listening within the greeting deadline when a Saber controller sends
  an unreadable frame before the pairing request. If no usable greeting
  follows, setup reports the unreadable reply.

- Retry a missing Bluetooth command handle during initial setup before asking
  for approval. Clear obsolete SiLabs capabilities and key references when
  reconfiguration confirms a Saber controller. Update websockets to 17.4.
- Show the Searwood 600 or XL 600 model on entries whose title identifies that
  product and whose controller model code is missing or shared with the Hub.
- Discover name-only Weber and Connect Hub advertisements in the supported
  capitalizations. Refresh an empty Bluetooth service table before attempting
  to identify a controller.
- Reject truncated cloud cook reports before updating readings or probe targets.
  Cooking stays unknown while the grill reports a cook mode without device
  state, or supplies an unknown cook mode and no usable activity evidence.

## 3.3.0rc16 — Saber Bluetooth setup

- Keep waiting for approval when the controller sends an unreadable Bluetooth
  message after the pairing request. If confirmation never arrives, the support
  report includes the response structure without sharing its contents.

## 3.3.0rc15 — Product-independent controller discovery candidate

- Identify Weber devices through valid manufacturer data, Weber service UUIDs, and scoped name hints. The opt-in **Check a nearby Bluetooth device** selector can surface devices with no known hint. Identification does not authorize setup writes. Recheck strict, protocol-specific GATT qualification on the selected connection before pairing, reauthentication, or reconfiguration. Unknown June-protocol IDs receive no guessed model identity. Ambiguous markers and shared-only service shapes remain blocked. The generic Silicon Labs OTA UUID is excluded from automatic Weber recognition. All new name-only candidates, including Hub and SmokeFire, receive the same read-only GATT qualification before setup writes. Existing detected or paired entries retain their established family when only a name hint is available. Qualified GATT markers appear in support reports as `protocol.gatt_markers`. [RC15 validation record](docs/validation/3.3.0rc15-readiness.md)
- The November 28 EP WiFi Thermometer follow-up is recorded against RC14. On the reported second attempt, pressing the power button once while three dashes were displayed let setup complete. This was not an RC15 trial and did not include a restart test.

## 3.3.0rc14 — EP thermometer greeting and Bluetooth diagnostics

- After physical approval, handle the thermometer's short greeting acknowledgement
  and request authenticated capabilities. Listen for replies on the optional
  status characteristic as well as the response characteristic.
- Record which adapter established pairing and its observed signal strength when
  available. The support report now shows when setup sent the greeting and
  requested capabilities.

## 3.3.0rc13 — EP-series pairing and SmokeFire fuel reporting

- Accept a SiLabs approval reply when the controller uses its own message
  counter. Read the full response when the controller signals a long read.
  Pairing still requires a verified handshake and matching cloud association.
- Keep the last reported fuel value while the same socket receives telemetry.
  An invalid field clears that gauge. A grill reporting off or disconnected
  clears both. After a reconnect, each fuel value expires 60 seconds after its original
  report unless the controller reports that field again.
- The SmokeFire false idle, cloud-status flicker and cooking-time connection
  gaps remain open.

## 3.3.0rc12 — SiLabs pairing wait candidate

- Wait for a SiLabs controller's notified pairing approval instead of reading
  its response characteristic. The most likely cause of the 3.3.0rc3 abort about
  0.1 seconds after the request is that read failing while approval was pending;
  an RC12 hardware result is still needed to confirm it. Reads remain a
  fallback when the characteristic cannot notify or the subscription fails, and
  a failed poll counts as no answer yet.
- End a pairing or reconnect wait as soon as the controller drops the link,
  including during an outstanding read, and report it as
  `appliance_disconnected` instead of a generic transport timeout.
- Candidate numbers 4 to 11 belonged to unpublished builds and are not reused.

## 3.3.0rc3 — probe-target beta candidate

- Consume incoming cloud frames between status polls so target changes and removals do not wait behind queued old sessions.

- Stop interpreting legacy plan IDs as probe types; preserve the OEM wired default when type is absent.

- Read active probe-program targets, including separate lower and upper sensors
  for ranges. Clear targets on session changes, stale program data and connection
  failures. Match embedded program identity because response sequences are
  independent; suspend optional reads after an ambiguous controller error.
- Accept the OEM all-zero primitive-program UUID used by manual alerts.
- Preserve zero-valued modern plan, step and prompt IDs instead of falling back
  to legacy fields. Keep settings and cooking controls outside the send boundary.
- Record the Searwood 600 contributor cook and its remaining compatibility gaps.
- Retain stable release history and the newest beta; preserve historical evidence
  before pruning superseded beta releases.

## 3.3.0rc2 — controller-family beta

- Raise the websockets runtime requirement from 17.1 to 17.3. Integration code is
  unchanged from 3.3.0rc1.
- Bind new automated and pending physical receipts to the changed runtime; rc1
  evidence does not carry over.

## 3.3.0rc1 — controller-family beta

- Move the broader 3.2.2 prerelease work to the 3.3 version line, leaving stable
  3.2.2 for the isolated read-only cloud hotfix from 3.2.1.
- Preserve RC6 behavior and its status/capability-only outbound boundary.
- Keep hardware evidence version-bound; the new candidate does not inherit
  full physical acceptance from historical RC6 observations.

Earlier prerelease and stable changes are preserved in the
[RC6 changelog](https://github.com/ProspectOre/weber-connect-unofficial/blob/v3.2.2rc6/CHANGELOG.md)
and the [published releases](https://github.com/ProspectOre/weber-connect-unofficial/releases).
