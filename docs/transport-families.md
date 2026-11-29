# Bluetooth transport qualification

The official Weber Connect Android app `2.12.0.2665` distinguishes legacy
June/Saber advertisements (company `0x07c5`) from SiLabs advertisements
(`0x0df2`). SiLabs appliances and portable probes have separate interpreters.
Saber and SiLabs appliances can share the `3103` command and `3108` response
characteristics while using different transport headers. Product names and a
usable GATT table alone cannot choose a frame parser.

## Discovery and pairing

Automatic and manual setup recognize candidates from the Weber company IDs,
the proprietary appliance and probe service UUIDs, or recognizable names.
Select **Check a nearby Bluetooth device** to inspect a controller that is
missing from the usual list. Home Assistant uses its existing scanner and
connects only to the device you select.

A model name or unrecognized model ID can help find a candidate. An unknown
protocol requires a read-only GATT check before cloud registration or pairing.
Saber and SiLabs share the Weber appliance service and its command and response
channels. The GATT-only path requires both Saber markers (a writable session
characteristic and notifications) or the SiLabs OTA service alongside those
Weber channels. The OTA service by itself cannot identify a Weber product.
Shared-only or conflicting layouts remain unqualified. The same check applies
to all new name-only setups. An existing pairing retains its proven transport
when only a name hint is available.

The pairing connection rechecks the GATT evidence for entries qualified this
way. Reconfigure and reauthentication keep that requirement even when the
advertisement has expired. The setup report includes the GATT marker names. If a proxy returns the
appliance service without its mandatory channels, setup can clear the GATT
cache and reconnect before attempting pairing.

Recognized legacy model IDs select the established Saber path. A valid
SiLabs advertisement supplies the protocol family and the GATT table
distinguishes an appliance from a portable probe. Portable probe readings
still require authenticated peer setup before direct Bluetooth use.

The SiLabs adapter uses a seven-byte header and a source-backed authenticated
setup flow: P-256 pairing request, physical confirmation response, ECDH plus
SHA-256 to derive AES-256-GCM, a plaintext companion greeting, and an encrypted
capabilities exchange. After a fresh physical approval, a one-byte greeting
acknowledgement (`0xF2`) or a plaintext frame with the confirmed version and
that type can prompt the encrypted capabilities read. Only an authenticated
capabilities reply can complete setup. Stored-key reconnect also requires an
authenticated greeting. Both the response and optional status characteristic
can deliver replies to the greeting. Reads, writes and
response counts are bounded. Invalid tags, keys, framing and duplicate
nonces/sequences within one connection are rejected. The transport header is
not GCM authenticated by the app protocol, and session freshness across separate
connections has no demonstrated challenge/response guarantee. Pairing
confirmation supplies a plaintext public key; GCM proves possession of that
exchanged key, not manufacturer identity. The integration separately requires
physical confirmation and association of the exact appliance with the newly
generated companion over authenticated HTTPS before saving an entry or keys.

After Bluetooth setup, the existing cloud association check must match the
BLE-confirmed appliance identity. Only then are keys saved in a separate Home
Assistant private (0600), atomic storage file; config data contains its reference
and a capability summary. This is private-file protection, not an encrypted-at-
rest or OS-keychain guarantee. Protect Home Assistant backups like other secrets.
A stored-key resume primitive is tested offline, but runtime does not call it:
replayed messages from an earlier connection cannot establish current capability
freshness, and a background BLE connection would compete with the phone. Normal
telemetry and recovery use only the existing authenticated cloud session. Replacement pairing preserves the old entry
until the new cloud association and private save succeed; deletion removes the
private record. Capabilities select available probe slots without name rules.

Portable service detection stops at a compatibility screen before cloud
registration, key generation, reading or pairing writes. Its offline decoder
parses the app's packed sequence/boot count, battery byte, sensor count and
signed deci-C samples; WASP uses ambient temperature and BATWOMAN uses the
coldest non-ambient segment. These application bytes have no demonstrated peer
authentication. Direct portable entries are rejected at runtime as well.
Link bonding, account association and device evidence remain prerequisites to
changing [ADR 0003](adr/0003-authenticated-telemetry-boundary.md). A probe whose
readings arrive through an approved controller uses that controller's cloud
path; no Bluetooth status is promoted to authenticated telemetry.

Tests use generated synthetic peers, mock storage and mock HA Bluetooth routes.
They do not establish any grill or probe's hardware acceptance. Unknown or
conflicting evidence still stops before credentials or commands are generated.

The static source for this contract is the official Android
`com.weber.connect` `2.12.0.2665` base APK (SHA-256
`b1c2669dfdaca50832e373d2ddaa3ff7d380653f84d14c679949c58772fd3be6`):
`ManufacturerData` and `ScanForAppliancesUseCase` for advertisements;
`SiLabsApplianceInterpreter`, `OutgoingSiLabsTransportHeader` and
`IncomingSiLabsTransportHeader` for framing; `PairingRequestMessage`,
`IncomingPairingResponseMessage` and `ExchangeKeysForSiLabsAction` for pairing;
`KeyUtils`, `SiLabsEncryptor` and `SiLabsSecureSessionManager` for security.
`BleEncryptorFactory` selects the Java SiLabs encryptor; its JNI library is
used by the separate JOSL path. All tests here use synthetic peers and frames.

## Hardware gates

See the [compatibility matrix](product-compatibility.md) for hardware results
by model, firmware, adapter, and release. Collect consented, sanitized
evidence for a new combination:

1. Manufacturer company ID, payload length, schema, model/SKU fields (redact
   serial/address), and GATT service/characteristic properties.
2. Greeting and pairing **structural** results: frame lengths, sequence/boot
   count, encryption flag, message type, accepted/rejected/timeout outcomes.
   Do not include keys, nonces, ciphertext or account identifiers.
3. Validate the independent secure-session implementation against consented
   device evidence, including protected identity persistence and reconnect
   behavior. Direct portable live readings remain disabled pending authentication.
4. Capability and message-version outcomes, cloud association, restart/reconnect,
   and a live cook or probe reading for the exact product/firmware candidate.

The Genesis [issue #65](https://github.com/ProspectOre/weber-connect-unofficial/issues/65)
trial reached the greeting after bypassing missing optional characteristics.
An RC14 frame summary for that controller is still needed to identify the
response format. SmokeFire cook and EP thermometer pairing results are listed
in the [compatibility matrix](product-compatibility.md).
