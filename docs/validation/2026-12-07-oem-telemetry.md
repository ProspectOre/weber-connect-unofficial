# Weber Connect Android telemetry and Home Assistant

The comparison used Weber Connect 2.13.0.2704 on the owner's Samsung tablet.
The APK fingerprint is `7642614468495b2d2c7b1d74e708a25633e5b5a7c755defca96c8d05f57a23ab`.
The observations below can be traced to the named classes in that APK.
Readable output from JADX was incomplete, so the request constants, timers,
response types and message sequence filter were checked in DEX bytecode.

| Question | What the Android app does | What matters for Home Assistant |
| --- | --- | --- |
| What makes a probe reading fresh? | The V2 interpreter dispatches cook reports (`0x80`), appliance status (`0x83`) and capabilities (`0x88`) separately. | Only a usable new cook report refreshes the probe. A status or capabilities reply can arrive during a probe outage. |
| Which version does a status read use? | The smart controller builds a read with the saved per-appliance message version. | HA starts at the paired version. A previously working RC16 entry can try version 10 on its next reconnect if the initial reads are rejected or silent. |
| How often does the app request status? | In the smart controller's Bluetooth secure-start path, it requests cook status immediately, then at 10 and 20 seconds. SiLabs has a similar three-read startup check. A separate appliance-status job sends immediately and every 10 seconds while its scope is active. The cloud-only connection observer also sends appliance-status reads, waiting about 10 seconds between sends. | The inspected cloud-only observer sends appliance reads without waiting for each reply. Its code supplies no periodic cook read. A cook-status request is marked as having no guaranteed response. HA already polls for cook status. When a quiet poll still receives explicit Wi-Fi and cloud connectivity, HA retries the cook read alone before considering a replacement socket. |
| What does the app call connected? | `ConnectionStates` tracks Bluetooth and Wi-Fi separately. Either connected transport can make the combined state connected. The cloud-state flow observes appliance status separately from cook data. | On the Samsung tablet, disabling Bluetooth hides the probe. To check Wi-Fi delivery, keep both radios enabled, place the Hub beyond Bluetooth range and record Android connection events alongside a changing physical probe. |
| What does the relay know? | The APK contains models for a flat connection state and a different nested device state. Static analysis did not establish a caller consuming the status GET in this app build. A prior response actually received by HA's client contained `success=true` and `connection_state=online`. | HA now records only a recognized online/offline value and check time on its existing pre-connection request. It can compare the relay's last observation, the appliance's reported Wi-Fi/cloud state, and the last probe report independently. |
| Can repeated messages look fresh? | `ApplianceMessenger` applies a per-message-class sequence filter to incoming sequenced messages, including session status. The V2 decoder carries the transport sequence into the decoded response. | HA ignores an exact repeat of the last cook report when sequence, payload, boot counter and nonzero uptime match. A new uptime, changed payload, reboot or an untimestamped legacy report can still update the entity. |
| How are probes identified? | Wired slots use a zero-based index and a one-based display number. The portable-target display path looks up a separate appliance by serial and SKU. UI slot counts depend on reported capabilities. | A linked portable probe and a wired slot have different identities. The EP-series WiFi controller has its own physical test record. A product catalogue entry alone cannot qualify its telemetry or pairing. |
| What are the temperature units? | Probe, case, and ambient temperature occupy separate TLV fields 10, 24 and 25. Wire measurements in tenths of a degree Celsius can become thousandths of a degree in higher-level models. The minimum signed short marks an unavailable probe temperature in the inspected converter. | HA decodes the three fields separately. Probe targets come from the active program step. A missing measurement, an absent target and a disconnected appliance have separate meanings. |

### Source anchors

- `SmartAppliance`, `SiLabsApplianceController`, their session-status timer tasks and `ApplianceControllerExtensionsKt` cover startup, polling and cloud-state observation.
- `V2ServerMessageInterpreter`, `ApplianceMessenger`, `IncomingSessionStatusMessage` and `MessageSequencer` cover normal message dispatch and repeat handling.
- `MessagingService`, `DeviceStateResponse` and `ConnectionStateResponse` describe the status endpoint and its response models.
- `GetDisplayableProbeSlotsUseCase`, `ProbeSessionStatusTLV_TLVKt`, `ProbeSessionStatusKt` and `ApplianceModel` cover probe identity, units and the product catalogue.

The Hub trial, earlier stock-app comparison, and family-specific hardware
records identify which behaviors have physical evidence.
[RC17 hardware results](3.3.0rc17-rc-physical.json) ·
[Earlier OEM comparison](2026-11-10-oem-comparison.md) ·
[Product compatibility](../product-compatibility.md)
