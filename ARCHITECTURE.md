# Architecture

3.0 runs entirely inside Home Assistant Core as a custom integration.

```text
Home Assistant config entry
          │
          ▼
  transport coordinator
          │
          └── one authenticated companion WebSocket

coordinator ──► two baseline native probe temperature sensors
            ├─► one connection binary sensor
            ├─► one last-successful-update timestamp sensor
            ├─► one alert event, fed directly by the socket when an alert arrives
            └─► capability-driven sensors and binary sensors when reported
                 (grill, target, battery, charging, cooking, connectivity,
                  fuel, wireless probes, sessions, timers, and burners)
```

There is no MQTT broker, separate web app, copied proxy secret, or
general-purpose remote GATT service.

## Setup lifecycle

1. Home Assistant Bluetooth discovery matches Weber manufacturer identifiers or
   the Weber local name through any connectable scanner.
2. The config flow generates an independent 16-byte companion ID, cloud device
   password, and transient 64-byte pairing value required by the hub protocol.
3. Home Assistant registers that private companion with Weber Cloud before it
   presents the companion ID to the hub. This ordering lets the hub publish the
   cloud association during the one-time Bluetooth approval session.
4. Home Assistant resolves the hub through `async_ble_device_from_address`.
5. `bleak-retry-connector` establishes GATT through the best local adapter or
   active proxy and re-resolves that path on every retry.
6. The integration claims the Weber session characteristic, negotiates the
   message version, submits the companion identity, and requires confirmation
   on the physical hub.
7. The integration waits for Weber's association list to contain the exact hub;
   it never treats local approval alone as proof of cloud access.
8. Home Assistant stores the companion ID, cloud device password, appliance ID,
   hub address, and negotiated message version. The transient pairing value is
   discarded.
9. Normal updates use the authenticated Weber Cloud companion so the app
   retains Bluetooth.

Registration necessarily precedes physical approval. If the flow is abandoned
after step 3, Weber may retain an unused companion record because its private
API exposes no supported revocation operation. No config entry is created and
Home Assistant retains no credential after the flow is discarded.

## Update policy

- Keep one authenticated companion WebSocket open and listen on it all the time.
  This leaves the hub's Bluetooth connection available to the official app. A new
  socket asks for cook status, capabilities and appliance status. After that, ask
  for appliance status normally every 10 seconds, and for cook status only when no cook
  report has arrived for 10 seconds, because some hubs push reports and others
  only answer.
- On a slow connection, use a shared poll every 10 to 20 seconds. Alternate cook
  and auxiliary reads. Recent independent cook reports can cover a cook turn.
  At least every other auxiliary turn goes to settings. A capability retry or
  one background probe read can use the intervening turn. Each poll ages from
  its own send, even when reports keep arriving for a different request.
  Shorten turns as the receiver recovers so that two turns fit within the
  30-second reading lifetime. Revert to the slower pace after a missed turn.
- Older answers sometimes arrive just after a later message. A pushed report
  alone cannot establish how quickly the hub processes requests. With only the
  subscription answers, allow one extra read during a check. With more evidence
  allow up to five per step, at least a second apart. A cook push can coincide
  with both the question and an extra read. Reserve space for recent polls and
  limit further reads until there is evidence of answers arriving after other
  sends. No timing inference grants permission to send a command.
- Keep the latest request time for retry deadlines and the earlier sends for
  estimating load. A delayed reply can arrive soon after a retry. It does not
  show that the receiver processed both requests. On slow links, budget three
  outstanding messages before another supporting read and reserve a fourth
  place for a command or retry. This models the test receiver. The real queue
  size is unknown. Age the estimate even if replies go missing. A reply that
  arrives before the first question goes out cannot satisfy the new check.
- A deferred settings request stays on the current connection. The receive
  loop gives it the next free turn unless the cook reading is within one poll
  of expiring. An answer, a disconnect or the end of the change cancels it.
- Replace the socket only when it fails, when a request cannot be sent, or when
  the bearer token is about to expire. A silent hub is not a failed socket: its
  pings detect a dead connection, and the hub can still push a report through it.
- After 15 seconds without a cook report, record the silence for diagnostics and
  keep reading on the same socket. A timely matching probe program or a valid
  reply to a pending capability request can show activity between cook polls.
  A well-formed refusal of an isolated background program read ends its turn
  but leaves the target unreadable. No auxiliary response refreshes the cook
  reading or clears an earlier silence. Report an
  error when the last reading reaches the 30-second limit, or after 15 seconds
  when no reading has ever arrived. Repeat every 15 seconds until a report arrives.
  When the hub says it is connected again, ask for cook status at once unless
  slow polls are already sharing the connection.
- A device that refuses a message version names the one it wants in the refusal. Use
  that version and repeat the initial requests at once on the same socket. While no
  cook report has confirmed the read version, silence, or a refusal that names no
  other version, switches to the other supported version.
- A refusal for any other reason means that the device can't answer now, for example
  while it shuts down. It changes nothing: a device that sends no reports is already
  reported as silent.
- Replace a socket that was delivering reports immediately and without an error.
  If the replacement fails before it has worked for 10 seconds, report the error
  and use increasing delays. A manual wake retries at once when no socket is open.
  On an open socket it requests a read, which can wait for the next shared turn
  on a slow link.
- A status update that Home Assistant cannot process is reported as an error with
  its original type and message. The socket stays open and later updates continue.
- Drop and count an unreadable, misrouted or malformed cloud message without
  closing the socket. If the relay check or the WebSocket upgrade returns 401, get
  a new bearer token once and continue from the refused step. Report the
  credential as rejected only if the new token is refused too. When no socket can
  be opened, retry at least every 10 seconds.
- If a controller refuses the pairing request's message version, ask again in the
  older version it names, or one version lower if it names none that works. Any other
  error leaves the request waiting for approval.
- Send a SiLabs greeting up to three times, 10 seconds apart, until the controller
  answers. A request to greet again, or a message from an earlier session, waits
  for the next one. If the controller says pairing is required and does not answer
  the current greeting, stop and ask the user to pair again.
- Setup waits up to 15 seconds for a connectable Bluetooth advertisement before
  it reports the hub unreachable. A hub that was just switched on, or just
  released by the Weber app, may not be visible yet.
- Local Bluetooth is used only for physically confirmed setup. Null-session
  status frames are structurally checksummed but not peer-authenticated, so
  they are never published as Home Assistant telemetry.
- Active probe programs use a narrowly scoped read (`0x0B`, probe type and slot)
  on the same authenticated socket. A program is a fact about a probe session, so
  it is read once and kept until the session's IDs leave the cook report, the
  device restarts or the connection is replaced. The current step selects a single
  target or a range. As a safeguard it is read again every minute.
  Only one of these reads is open at a time, because neither replies nor errors
  name the request they answer. An open read ends with its reply, an error or its
  30-second window. Its slot stays reserved for that window if the session ends first, so
  its reply isn't used for the next session. A reply that comes even later can only be
  mistaken if the next session has the same program and plan IDs, and the next read
  corrects it.
  Every failure (refused, unreadable, mismatched or unanswered) is handled the same
  way: known targets stay, and the slot is read again after 30 seconds, doubling to
  at most five minutes. An error while a target read is open never counts against
  the connection. If a status read was refused instead, the next one is refused too
  and normal recovery applies. During a change only sessions not asked about before are
  read, so a refused retry can't end the change.
  Each reply is read in the layout its own version names, as in the Weber app.

The coordinator normalizes cloud status into one stable state shape. Probe
1 and Probe 2 form the baseline entity set. Probe 3, Probe 4, and other
appliance-specific entities are added only when decoded status reports the
corresponding capability. This includes hub power, appliance connectivity,
fuel, cook status, wireless-probe details, countdowns, and burner state. Once
created, probe entities retain their physical slot identity while current
values may become `Unknown`. An always-visible connection binary sensor reports
the current cloud state and method, while a timestamp sensor preserves the
last successful read. Entity unique IDs use the config entry's hub address plus
a semantic key, so a proxy change or user-visible rename does not create new
entities. Reported software and hardware versions update Home Assistant's
device registry metadata.

## Security boundary

Home Assistant owns Bluetooth adapters, ESPHome credentials, proxy allocation,
config-entry storage, entity permissions, and diagnostics download. The
integration receives only a resolved `BLEDevice` and never reads `.storage` or
contacts an ESPHome proxy directly.

Weber Cloud credentials are generated per hub. Diagnostics redact the hub
address, appliance and companion IDs, cloud password, and legacy secret-key
fields. Raw protocol frames and recipe metadata are excluded. Cloud and pairing
operations have bounded timeouts. The integration sends no
command until the owner allows controls in the settings. What each choice allows is in the
[cook control boundary](docs/adr/0004-cook-control-boundary.md).

## Private protocols

`saber_frames.py` implements Weber's observed null-session pairing and protocol
decoding. `weber_cloud.py` and
`weber_cloud_socket.py` implement the minimal companion
REST/WebSocket surface for association and live appliance telemetry.
`cook_commands.py` encodes the few permitted commands, and `cook_controls.py`
sends each one once and confirms it from a later report.
`programs.py` decodes bounded program details solely to derive probe targets;
titles and prompt text are discarded. Cook-history, recipe-library, instruction
and ignition APIs remain outside the runtime. These interfaces are private and
can change without notice.

The pairing decoder accepts only a complete transport frame whose declared
length, envelope CRC, terminal marker, and setup message type verify. Status
frames on that unauthenticated path are rejected. The cloud decoder accepts
status only when the routing source is the configured appliance and the target
is the generated companion. Pairing-response public-key bytes and the envelope's
reserved verification byte are decoded only to validate the observed wire
shape; they are never persisted or used as credentials. The obsolete manual
cloud-association endpoint and unused generated private-key field are absent
from the runtime.
