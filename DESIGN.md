# Design guide

For anyone changing what people see or press in this integration. It has no screens of its
own: every entity, form and message is drawn by Home Assistant, in the user's own theme.

## Who it is for

People cooking on a Weber device who want its readings, and sometimes its controls, in Home
Assistant. They may be outdoors, on a phone and near a fire. It should feel calm and honest.

## Rules

- Use only Home Assistant's own entities, forms and errors. Follow its
  [entity naming](https://developers.home-assistant.io/docs/core/entity/#entity-naming) and
  [form](https://developers.home-assistant.io/docs/data_entry_flow_index) guidance. No custom
  card, color or HTML.
- **Show only what the device reports.** Never show a requested value as if it were done. A
  value waiting to be confirmed has its own field, and that field is empty the rest of the time.
  A step with no value to show, such as preparing a shutdown, is a switch that is on while it
  can be confirmed.
- **Two steps for anything that acts on a fire.** Give both steps the same first words and a
  number, such as "Shutdown 1: prepare" and "Shutdown 2: confirm", so that they sort in order.
  When one confirm serves several controls, start each with what it changes, such as
  "Burner 1: choose level", and name the confirm so that it sorts right after them, such as
  "Burner change: confirm".
- **Put what tells two controls apart first.** Home Assistant cuts long names off on a phone.
  On a control, a probe's nickname comes after its number.
- Home Assistant sorts a device's controls by name. Choose names that put setting and
  starting before clearing and stopping, such as "Timer 1: start" and "Timer 1: stop".
- The button on a warning says what it allows, such as "Allow grill controls".
- Name readings as things, such as "Burner 1 level". Name controls so that the action is clear.
- Every message says what happened, whether anything was sent, and what to do next. Give
  temperatures in both units in a message, because it can't follow the user's setting.
- Choosing less access always works at once. Choosing more risk shows a warning that has to
  be accepted.
- Say plainly what has never been tested on a real grill.
- Use short, plain sentences. Write "device" where a grill or a Hub could be meant.

## Where the text lives

`strings.json` holds every name and message, and `translations/en.json` is the same file.
`tests_native` checks names, warnings and errors.

## Owner decisions

- 24 December 2026: read-only is the default. Burner controls ship in the beta behind an
  extreme override with warnings. There is no control that lights a grill.

## Choices made while building

Made during the work, not decided in advance by the owner. Change one here when it changes in
the integration. The other options that were considered follow each choice.

3.4.0b9, December 2026:

- While a burner that lists no levels is lit, every burner change is refused, because its level
  is unknown. *Or: allow only turning other burners off, or hide all burner controls.*
- That burner gets no level control. *Or: show it as unavailable, or offer only "off".*
- Bluetooth errors give fixed advice and name no adapter or proxy. When the device can't be
  reached, the advice depends on whether an adapter can see it. *Or: keep Home Assistant's text with the names removed, or use one
  message for everything.*
- A cloud network error says to check Home Assistant's internet connection, with no technical
  name.
  *Or: show the type of error.*
- After a grill restarts, its optional controls are unavailable until it says what it supports.
  It is asked again with gaps that grow to five minutes. *Or: leave the controls on, or ask at
  a fixed pace.*
- The last 256 alerts are remembered for a minute, to leave out repeats. No alert is dropped,
  but one may show twice in a flood. *Or: limit how many are shown.*
- Setting a probe target waits up to 15 seconds for the device to store it, shows no progress,
  then starts it once. *Or: show "starting", give up without starting it, or send the start
  twice.*
- An unreadable reply during pairing is ignored while waiting goes on. *Or: say so at once and
  offer to try again.*
