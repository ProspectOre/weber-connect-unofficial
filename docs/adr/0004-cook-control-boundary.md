# ADR 0004: Cook control boundary

## Status

Accepted for the 3.4.0 beta. Tested only against simulated devices. No
command has been sent to a physical controller.

## Context

The integration only read data through 3.3.0. People want to set a probe target
or start a timer from Home Assistant. The same connection can also carry commands
that light a grill or change its heat, so controls need a boundary that a coding
mistake or an automation cannot cross. Weber accepting a command does not show
that the controller acted on it, and controller errors do not name the request
they answer.

## Decision

What Home Assistant may change is the user's choice, made in the entry's settings:

| Choice | What it adds |
| --- | --- |
| Read-only (default, including after an upgrade from 3.3.0 or earlier) | Nothing. No control entity exists, and the connection refuses every command. |
| Controls | Probe targets, timers, the device's own name, the display unit and what the display shows |
| Controls and grill | Light, grill temperature and shutdown, after a warning |
| Extreme override | The level of a lit burner, and turning one off, after a second warning about fire and gas |

- Choosing less removes the controls that are no longer allowed.
- The device decides the rest. A control beyond probe targets, timers, name and unit
  appears only if the device reports that it supports it. An entry's name or model
  number never grants a control.
- The connection checks the choice, the device's own report and, for burners, the
  latest state again just before it sends a command.
- `cook_commands.py` defines every command as a type with fixed limits and builds its
  bytes. Nothing accepts a message type or payload from a caller. The telemetry
  allowlist is separate and unchanged.
- **Ignition has no command, and neither does any other valve request.** Guided cooks,
  starting a cook, changing grill mode and Wi-Fi have no command either.
- The light can only be switched over. Its state is not reported, so it is a button
  and its result is not claimed.
- Grill temperature can change only while the grill reports that it is cooking in its
  ordinary grill mode with a target. It stays within every range the grill reports,
  and within 60 to 316 °C. Without a reported range there is no control.
- Shutdown takes two steps: prepare, then confirm within one minute. Each preparation
  allows one attempt. It is sent only while the grill reports that it is cooking. A
  later report of shutting down, off or idle counts as success. Its bytes are fixed
  and hold no temperature or burner request.

### Burners

A burner command carries the level of every main burner, so all of them must be clear.

- Choosing a level sends nothing, and shows that level as waiting. A separate button
  confirms it within one minute, once.
- It is sent only if a report less than two seconds old shows the grill cooking in
  manual mode and gives the type, state, level and lock of every main burner. Each lit
  burner must also report a flame, and a burner that is off must not.
- It changes exactly one burner, which must be lit and unlocked. It never opens a
  closed burner, and it always leaves one lit. Use shutdown to turn off the last one.
- A new level counts as done only while the burner still reports a flame, and off only
  when the flame is gone.
- A lit infrared broiler blocks the change, and it has no control.
- **Remaining risk:** if someone turns a knob between the grill's report and the command,
  which is the delay through Weber's cloud plus up to two seconds, the command can ask
  that burner to return to its reported level. The warning tells people to stand at the
  grill and leave the knobs alone meanwhile.

### Every change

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
- Probe targets, timers, name and display have a test plan for the Connect Hub only. On
  a grill they are untested too.
- Grill controls and burner controls ship without a hardware result. Their warnings
  and the release notes say so until a tester confirms them on a named grill.
- Any further control needs its own typed command, limits and confirmation, and a
  change to this record.
