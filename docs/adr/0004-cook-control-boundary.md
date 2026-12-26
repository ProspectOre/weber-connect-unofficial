# ADR 0004: Cook control boundary

## Status

Accepted for the 3.4.0 beta. Earlier beta builds exercised timers, probe targets, unit and name on
one real Connect Hub. Grill controls and the changes described here require physical acceptance.
Simulation cannot establish grill behavior. No command has been sent to a real grill.

## Context

The connection that carries readings can also carry commands that light a grill or change its
heat, so controls need limits that a coding mistake cannot cross. Weber accepting a command does
not show that the controller acted on it, and controller errors do not name the request they
answer.

## Decision

The owner chooses access in the entry settings. Read-only is the default, including an upgrade
from 3.3.0 or earlier without a saved choice.

| Choice | What it adds |
| --- | --- |
| Read-only | No controls or commands |
| Controls | Probe targets, timers, device name, display unit and display content |
| Controls and grill | Light, grill temperature and shutdown after a warning |
| Extreme override | Change the level of one lit burner or turn it off after a second warning |

Choosing less removes disallowed controls and turns off the override. A running session uses the
intersection of its loaded grant and the current saved choice. Unload revokes access before
waiting for any cleanup, even if unload fails. Only a new setup can raise access. Saved choices
survive a downgrade.

The device must report support for optional controls. A name or model never grants access. Each
connection starts without permission. Require a cook report in the current message version before
any command and a capability report on that connection for light, shutdown, display content, grill
and burner commands. Keep reported probe limits across reconnects. An unclear answer disables
targets until a clear one. Existing entities may become unavailable while reconnecting.

`cook_commands.py` builds bytes from typed commands with fixed limits. The telemetry allowlist is
separate. Nothing accepts a message type or payload from a caller. There is no ignition, cook
start, guided cook, mode change, Wi-Fi or other valve command. The light is a toggle and its
result cannot be confirmed.

## Checks before sending

- Bind each change to the specific cook report used to calculate it. If another cook report
  replaces it before sending, refuse the change. Check the current access and connection at each
  send.
- Heat, burner and shutdown commands require the latest reported device state to be active, read
  again for each change. The cook report must be under two seconds old at the socket write. For
  heat and burner commands the state must be too, so a grill that answers slowly refuses them.
  Shutdown accepts an older state from the same check, because a slow answer must not stop someone
  turning a grill off. A partial settings reply without a state cannot refresh it. Any state other
  than active, or mode zero, cancels the pending check and clears prepared temperature and burner
  choices.
- Grill temperature requires ordinary grill mode and a reported target. Use the intersection of
  every reported range and 60 to 316 °C. Without a usable reported range there is no control.
- Shutdown requires a recognised active cooking mode. Cleaning and unknown modes are excluded. A
  later shutting-down, off or idle report can confirm shutdown.
- Temperature and burner changes require a clocked report newer than the last one. Measure age
  from receipt of the frame, before any other I/O. A missing clock never authorises heat. Devices
  that never report a clock can still provide readings, timers and probe targets.
- Track the greatest uptime per boot on a connection. Reject older boots and backwards uptime for
  decisions and publication. If a second report advances from a backwards clock without an
  intervening newer report, accept it as a readings baseline only. Every command is refused until
  a higher boot, uptime above the old greatest, or a new connection. A higher boot ends running
  changes as unconfirmed and clears preparations. One further newer report is needed for heat. A
  new report with an equal uptime keeps readings current, because a device clock may be coarse. It
  cannot renew the age used for a command or confirm a change.
- Burner controls require a strictly parsed inventory with unique IDs, types and stop counts,
  matching the reported count when present. Status rows must match the inventory exactly. Main
  burner IDs must run from zero without gaps. All states, locks and levels must be clear, each lit
  burner must report flame, and each off burner or broiler must explicitly report no flame. A lit
  broiler blocks the change. In manual mode, change only the selected lit, unlocked burner and
  leave at least one lit. Never open a closed burner. Use shutdown to turn off the last one. Check
  the selected index and level against the same report at send time. Confirmation requires all
  burner states and levels to match. An unknown burner type rules out burner controls. The
  reported level shows what the controller accepted, not measured gas flow.

The temperature command also selects grill mode. A cook can end after the report and before the
command reaches the grill. Whether the grill would ignore it or heat again is unknown. Stay at the
grill and check this on real hardware before relying on the control. Someone can also turn a knob
during the cloud transit or the short report window. A burner command carries all main burner
levels and may restore the earlier reported level. Leave the knobs alone while using it.

## Every change

- Temperature, shutdown and burner changes take two steps within one minute. A choice is usable
  once. If a different choice replaced it less than two seconds ago, refuse confirmation and leave
  the newer choice pending so it can be checked. Repeating the newer choice does not shorten that
  wait. A first choice can be confirmed immediately. This stops a slip, not an automation, which
  can perform both steps.
- Refuse a second change immediately while one is running. Nothing is sent and a prepared choice
  remains available until expiry. For urgent shutdown, use the grill itself. A change only uses an
  already open, reporting connection. Never queue, resend or continue a change across connections.
- Require an unambiguous record for every decision. Duplicate slots or decision fields, incorrect
  widths, missing required fields and contradictory limits cannot authorise or confirm a command.
  Ask for current state before every change. Wait for an answer or the read timeout before asking
  again, because a slow Hub lost commands when it was asked faster.
- Probe targets must exceed the current probe temperature and fit the reported limits and fixed
  bounds. With no reported limits use 60 to 220 °F, subject to the 300 °C ceiling. Reported but
  unusable limits or no overlap disable the control and cause a clear refusal before removing an
  old target. An unusable record that names its probe affects that probe alone.
- A simple target may be removed or replaced. After removal, check the newest report and limits
  before sending the plan and again before starting it. The slot must be free and unique, the
  temperature known and below the target, and the target readable and within limits. If this fails
  after removal, report that the target was not replaced. Never restore or replay. Guided cooks
  are never changed.
- Name and unit changes require a readable, different current value. A timer start needs a free or
  completed slot. An omitted timer is idle. Both the total duration and the elapsed time since
  sending must agree within five seconds. A timer that started earlier cannot confirm the request
  if it exceeds that tolerance.
- Confirm only from a later relevant report showing the requested change. For clocked devices a
  cook report must be newer than the one at the write. Reads for another probe cannot end a
  change. During a change read only the affected slot. Wait up to 45 seconds for confirmation,
  then report it as unconfirmed on timeout, error or disconnect. A refusal before writing says
  nothing was sent and is counted separately. A device can receive a command and ignore it. Check
  the device before trying again.

Settings and program answers can update displayed values immediately using the current
connection's last cook report. They do not renew its age, silence deadline, recovery counters or
last successful update, and cannot confirm a cook change. Without a current cook report they
publish nothing. An idle, shutting-down or off device shows no grill target or heating status even
if it repeats a mode. Finished probe cooks retain their targets. Entities show reported targets.
Unconfirmed choices stay in their separate preparation fields.

A plain kitchen timer counts as cooking only when device state is missing or unknown. Probe and
timed sessions retain their own cooking rules. Decode alerts using the message version and require
the complete layout for each kind. Reject out-of-range timer and probe slots. Cook, probe and
trigger alerts require a program ID and cannot be inferred from a plain timer.

An unconfirmed change needs a person to check the device. It is never retried, because the first
attempt may have worked. The access warnings and release notes must say that grill and burner
controls are untested until a tester confirms them on a named grill.

Any further control needs a typed command, limits, confirmation rules and a change to this record.
