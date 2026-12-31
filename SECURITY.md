# Security policy

## Supported versions

The latest released version receives security fixes. Use the
[latest stable release](https://github.com/ProspectOre/weber-connect-unofficial/releases/latest)
for everyday use. Use the same private reporting channel for stable and beta.

## Reporting

Use GitHub's private **Report a vulnerability** form. If private advisories are
unavailable, open an issue requesting maintainer contact without technical
details and continue privately.

Never publish config-entry exports, companion keys, cloud passwords or tokens,
MAC addresses, appliance IDs, Weber account details, packet captures, or
unredacted diagnostics.

## Trust boundaries

- Home Assistant Core owns config-entry storage, Bluetooth adapters, ESPHome
  proxy credentials, connection-slot allocation, and entity authorization.
- The integration resolves hubs only through Home Assistant's documented
  Bluetooth API and uses `bleak-retry-connector` for bounded connection retry.
- The integration never reads Home Assistant `.storage`, contacts ESPHome
  proxies directly, or exposes a general-purpose GATT transport.
- Every local connection is released in `finally`, including cancellation and
  protocol failure paths.
- Diagnostics redact the hub address, appliance and companion IDs, cloud
  password, companion keys, and appliance public key. The Repair for rejected
  credentials adds neither the hub's name nor its saved data to the file. Home
  Assistant still puts the hub entry's random ID in the Repair's ID and the file name.
- Cloud REST requests are restricted to the expected HTTPS origins with
  same-origin redirects and bounded compressed/expanded bodies. WebSocket
  requests are restricted to WSS.
- Bluetooth is used for physically confirmed companion setup only. The
  observed null-session status protocol does not authenticate its peer, so
  those local telemetry frames are rejected rather than published.

## Cloud security model

The integration generates its own random companion identity. It does not ask
for a Weber email/password and does not copy a phone secret. Pairing still
requires physical access and confirmation on the hub.

The app-global Weber client values in source identify Weber's application, not
an individual user. The generated companion password, transient pairing value,
and bearer token are sensitive per-install credentials.

Weber's cloud API is private and undocumented. The default **Phone + Home
Assistant** mode sends only companion registration/authentication, exact-hub
association checks, messaging wake-up, read-only status subscription, and
current-status requests to Weber. Version 3.3.0 can also read program details for
reported probe targets.

From 3.4.0 the owner can allow changes in the integration's settings. The default is
read-only, also when upgrading from 3.3.0 or earlier, and then the connection refuses every command.
The choices are cook controls (probe targets, timers, name and display), grill controls
(light, temperature during a cook, and shutdown) and an extreme override for burners
that are already lit. Grill controls and the override each need a warning to be accepted.

**Anyone who can control entities in Home Assistant, and any automation, can use the
controls you allow.** Grill and burner controls act on a live fire and have never been
tested on a real grill. The second press that some of them need stops a slip, not an
automation. See the [cook control boundary](docs/adr/0004-cook-control-boundary.md)
for the limits on each one.

The integration does not configure Wi-Fi, install or start recipes, ignite
appliances, open a closed burner or change grill mode. Weber exposes no supported
companion-revocation API; deleting the Home Assistant config entry removes the
local credential but may not remove Weber's server-side companion record.
The same applies when setup is abandoned after cloud registration but before
the config entry is created.

## Supply chain

Releases must pass Ruff, strict mypy, Bandit, CodeQL, dependency auditing,
Home Assistant Hassfest, HACS validation, native config-flow tests, and protocol
tests. GitHub Actions use immutable commit SHAs.
