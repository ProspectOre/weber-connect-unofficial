# ADR 0004: Cook control boundary

## Status

Accepted for the 3.4.0 beta. Tested only against a simulated Hub. No
command has been sent to a physical controller.

## Context

The integration only read data through 3.3.0. People want to set a probe target
or start a timer from Home Assistant. The same connection can also carry commands
that light a grill or change its heat, so controls need a boundary that a coding
mistake or an automation cannot cross. Weber accepting a command does not show
that the controller acted on it, and controller errors do not name the request
they answer.

## Decision

- The integration can start or cancel a timer, and set or clear a one-temperature
  probe target. `cook_commands.py` defines these as typed commands and builds
  their bytes. It can also change the Hub's own name and the unit on its display.
  Nothing accepts a message type or payload from a caller. The
  separate telemetry allowlist is unchanged.
- Controls exist only for the Connect Smart Grilling Hub, identified by its model
  ID and by not being named as another product. `CONTROL_MODELS` in
  `products.py` lists the cleared products. Add one only after its owner has
  confirmed the controls on it. Some grills share the Hub's model ID, so nothing is
  sent to a supposed Hub once it has reported burners.
- The light has no command. The Hub has no light, and the known message only
  switches a light over without reporting its state, so it could not be confirmed.
- Shutdown is built but cleared for no product. `SHUTDOWN_MODELS` in `products.py`
  is empty, so no install shows it, and the connection refuses to send it. Turning
  it on is a code change, made after a tester has confirmed it on that grill.
- Shutdown takes two steps: prepare, then confirm within one minute. Each
  preparation allows one attempt. It is sent only if the grill says it can shut
  itself down and reports that it is cooking. A later report that the grill is
  shutting down, off or idle counts as success.
- The shutdown bytes are fixed. They hold no temperature, burner or ignition request.
- Ignition, burners, valves, any other grill mode and grill temperature have no
  command.
- A target set outside a guided cook can be replaced or cleared. A guided cook
  is never changed.
- Commands run one at a time. Each is sent once, over a socket that is already
  delivering reports from a Hub that is on. Commands are never queued, resent or
  sent after a reconnect, and never open a socket.
- Every change starts by asking the Hub for its current state. Nothing is sent if
  the slot is in use by a guided cook, if its state is missing or unfamiliar, or
  if the Hub does not answer.
- A name or unit is sent only if the Hub reports the current one and it differs.
- Only a later report that shows the change counts as success. After 15
  seconds, a controller error or a closed socket, Home Assistant reports that the
  change was not confirmed. If an old target was already removed, it says so.
- Replacing a target removes the old one, waits for the Hub to show that it is
  gone, then sends and starts the new one.
- Targets stay within the probe limits the controller reports, or 60 to 220 °F
  when it reports none. A fixed ceiling of 300 °C applies either way.
- An entity shows only the target the Hub reports, not the one requested.

## Consequences

- An unconfirmed change needs a person to check the Hub. Home Assistant does not
  retry it, because the first attempt may have worked.
- Home Assistant cannot set a target if the controller refuses to return target
  details, because the change could not be confirmed.
- Any further control needs its own typed command, limits and confirmation, and a
  change to this record.
