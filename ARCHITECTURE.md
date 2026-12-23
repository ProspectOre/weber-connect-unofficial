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

- Retain one authenticated companion WebSocket and request fresh
  status on a start-to-start 10-second cadence while healthy. This leaves the hub's Bluetooth
  connection available to the official app. A serialized reader consumes incoming
  status and program replies between polls, so queued old sessions cannot be
  republished as fresh data. The next poll or manual wake cancels and awaits the
  pending read before starting another. The first between-poll transport failure
  permits one immediate fresh-connection attempt within the request deadline,
  which may extend the cadence. A repeated failure reaches escalating backoff;
  only a healthy polling interval resets that delay. Status-processing callback
  errors use the same error callback and retry path so one bad update cannot
  silently end the background task. Their original exception type and message
  remain in the reported failure for diagnosis.
- When the hub is silent but the socket has not failed, keep that socket open and
  listening through the reconnect delay. A pushed cook report is published and
  ends the interruption. Otherwise the socket is closed and replaced when the
  delay ends. The 30-second limit on displayed readings is independent of this.
- While the hub leaves reads unanswered, renewals and replacements ask only for
  cook and appliance status, not capabilities. Once 12 requests have gone out in
  the last 60 seconds, a renewal only listens and a new socket asks only for cook
  status.
- Drop and count an unreadable, misrouted or malformed cloud message without
  closing the socket. If the relay check or the WebSocket upgrade returns 401, get
  a new bearer token and try both once more before reporting the credential as
  rejected. When no socket can be opened, retry at least every 10 seconds.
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
  on the same authenticated socket. Responses must come from the authenticated
  controller and match the current in-flight probe, program, plan and version.
  The controller assigns independent response sequences; it does not echo
  request or session IDs. Session changes discard targets but retain the original
  outstanding read owner until its reply is consumed or the connection resets.
  Undecodable replies retain that owner because their slot cannot be trusted;
  optional targets remain unknown until an attributable reply or reconnect.
  The current step selects a single
  target or a range. Program data refreshes at most every 30 seconds per active
  probe and expires after 60 seconds; session changes and reconnects discard it.
  Controller errors retain normal failure/recovery behavior. An error while a
  program read is pending suspends optional reads until the entry is reloaded,
  preventing repeated optional-read failures from disrupting temperature updates.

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
operations have bounded timeouts. The integration is read-only.

## Private protocols

`saber_frames.py` implements Weber's observed null-session pairing and protocol
decoding. `weber_cloud.py` and
`weber_cloud_socket.py` implement the minimal read-only companion
REST/WebSocket surface for association and live appliance telemetry.
`programs.py` decodes bounded program details solely to derive probe targets;
titles and prompt text are discarded. Cook-history, recipe-library, instruction,
and control APIs remain outside the runtime. These interfaces are private and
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
