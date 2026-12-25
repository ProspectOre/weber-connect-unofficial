# ADR 0004: Cook control boundary

## Status

Accepted for the 3.4.0 beta. Timers, probe targets, the unit and the name were sent to
one real Connect Hub from an earlier build of this beta. Everything else was tested only
against simulated devices. No command has been sent to a real grill.

## Context

The integration only read data through 3.3.0. People want to set a probe target
or start a timer from Home Assistant. The same connection can also carry commands
that light a grill or change its heat, so controls need limits that a coding
mistake cannot cross. Weber accepting a command does not show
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

- Choosing less removes the controls that are no longer allowed, and turns the override off.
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
- Temperature, shutdown and burner changes take two steps: choose or prepare, then confirm
  within one minute. Each choice can be confirmed once. **This stops a slip, not an
  automation.** An automation can press both buttons, and Home Assistant can't tell who
  pressed them. The limits below apply either way.
- A temperature or burner change is sent only if the device's own clock shows that it made
  its report after the last one, and the report arrived less than two seconds ago. A
  device that reports no clock can't be sent one.
- Grill temperature can change only while the grill reports that it is cooking in its
  ordinary grill mode with a target. It stays within every range the grill reports,
  and within 60 to 316 °C. Without a reported range there is no control.
- **Remaining risk for grill temperature:** the message that carries it also selects grill
  mode. If the cook ends between the report and the command, the grill receives it after
  stopping. Whether it would ignore it or heat again is unknown, so the warning says to
  stay and watch. The first test on a real grill should check exactly this.
- Shutdown is sent only while the grill reports that it is cooking. A
  later report of shutting down, off or idle counts as success. Its bytes are fixed
  and hold no temperature or burner request.

### Burners

A burner command carries the level of every main burner, so all of them must be clear.

- The field holds only a level waiting to be confirmed. A sensor shows the level that the
  grill reports.
- It is sent only if the report shows the grill cooking in manual mode and gives the type, state, level and lock of every main burner. Each lit
  burner must also report a flame, and a burner that is off must not.
- It changes exactly one burner, which must be lit and unlocked. It never opens a
  closed burner, and it always leaves one lit. Use shutdown to turn off the last one.
- A change counts as done only if every main burner reports the level and flame that was
  sent. That is the level the grill accepted. It is not a measurement of the gas.
- A grill with any burner of an unfamiliar kind gets no burner controls.
- A lit infrared broiler blocks the change, and it has no control.
- **Remaining risk:** if someone turns a knob between the grill's report and the command,
  which is the delay through Weber's cloud plus up to two seconds, the command can ask
  that burner to return to its reported level. A newer report can also have left the
  grill just before the request for it. The warning tells people to stand at the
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
- A probe target must be above the probe's temperature. A real Hub accepts a lower one and
  then drops it.
- If the connection refuses a command before writing it, Home Assistant says that nothing
  was sent and counts it apart from unconfirmed changes.
- Only a later report that shows the change counts as success. After 45
  seconds, a controller error or a closed socket, Home Assistant reports that the
  change was not confirmed. If an old target was already removed, it says so.
- While a change runs, Home Assistant waits for each answer before it asks again. A real
  Hub that was answering slowly lost commands when it was asked faster than that.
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
- Probe targets, timers, name and unit were tried on a Connect Hub only. On
  a grill they are untested too.
- Grill controls and burner controls ship without a hardware result. Their warnings
  and the release notes say so until a tester confirms them on a named grill.
- Any further control needs its own typed command, limits and confirmation, and a
  change to this record.
