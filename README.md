# Wollongong Sportsgrounds

[![Validate](https://github.com/dgaust/wollongong-sportsgrounds/actions/workflows/validate.yml/badge.svg)](https://github.com/dgaust/wollongong-sportsgrounds/actions/workflows/validate.yml)
[![hacs](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz)

A Home Assistant custom integration that reports whether a Wollongong City
Council sportsground is open. It reads the public
[sportsgrounds status page](https://wollongong.nsw.gov.au/places/sport-and-fitness/sportsgrounds)
and creates entities for the ground you choose.

Add the integration once per ground you want to watch — each instance is a
separate device with its own entities.

## Entities

For each configured ground you get one device with:

- **Binary sensor** (the device's primary entity) — `on` when the ground is
  fully **Open**, `off` for anything else (Closed, Partially Closed, Closed at
  request of club, …). Uses the `opening` device class, so the UI shows
  *Open* / *Closed*. Attributes: `status` (raw text), `ground_url`,
  `status_last_changed` (Council's change time, ISO 8601) and
  `status_last_changed_text` (Council's raw wording). The last-changed values
  are duplicated here so automations can read them from the same state that
  triggers them (see [Automations](#automations)).
- **Status sensor** — the status text exactly as Council publishes it
  (`Open`, `Closed`, `Partially Closed`, …). Use this when you need the precise
  wording rather than a yes/no.
- **Status last changed sensor** — a timestamp of when *Council* last changed
  the ground's status (from the ground's "See details" page), not when this
  integration polled. Council inspects grounds daily; if this isn't today's
  date it just means the status hasn't changed since their last inspection.

> The binary sensor is deliberately strict: it's only `on` for a plain "Open".
> If you want to treat "Partially Closed" as playable, read the **Status
> sensor** text in your automation instead.

## Automations

To notify on every genuine open/close, include the interim states in the
trigger `from:` lists — the binary sensor briefly goes `unavailable` during a
source outage or restart, and a strict `on → off` trigger would miss a change
that passed through it:

```yaml
triggers:
  - trigger: state
    entity_id: binary_sensor.<your_ground>
    from: ["off", "unavailable", "unknown"]
    to: "on"
    id: Open
  - trigger: state
    entity_id: binary_sensor.<your_ground>
    from: ["on", "unavailable", "unknown"]
    to: "off"
    id: Closed
```

That fires on any real transition. It can also fire once after an outage that
recovers to the *same* status. To suppress that without a cross-entity race,
add a condition that reads the last-changed time **from the trigger's own
state** (only notify if Council changed the status recently):

```yaml
conditions:
  - condition: template
    value_template: >
      {{ trigger.to_state.attributes.status_last_changed is defined
         and (now() - as_datetime(trigger.to_state.attributes.status_last_changed))
             < timedelta(hours=3) }}
```

Reading `trigger.to_state.attributes.status_last_changed` (rather than the
separate *Status last changed* sensor) avoids a race: that sensor updates a
moment after the binary sensor, so a condition reading it at trigger time can
see a stale value.

## Installation

### HACS (custom repository)

1. HACS → ⋮ → **Custom repositories**.
2. Add `https://github.com/dgaust/wollongong-sportsgrounds`, category
   **Integration**.
3. Install **Wollongong Sportsgrounds**, then restart Home Assistant.

### Manual

Copy `custom_components/wollongong_sportsgrounds` into your Home Assistant
`config/custom_components/` folder and restart.

## Configuration

Settings → Devices & Services → **Add Integration** → *Wollongong
Sportsgrounds*. Pick a ground from the dropdown (populated live from the
Council page) and submit. Repeat to add more grounds.

## Lovelace card

The integration ships a small dependency-free card that shows a ground's status
over a background image, with a theme-coloured "frosted" bar along the bottom
holding the ground name and last-changed time on the left and the status pill on
the right. When the ground is not open, **only the background turns greyscale** —
the bar, text, and pill keep their colour. A `compact` option gives a shorter
single-row card over a generated soccer pitch.

The card's JavaScript is served by the integration and registered as a
dashboard resource for you (no manual resource needed unless your resources are
managed in YAML, in which case the log names the one to add). It follows your Home Assistant theme — the
open/closed badge uses your **primary**/**accent** colours and the text uses the
**primary**/**secondary** text colours (with green/red as fallbacks). It has a
**visual editor** — add it from the dashboard card picker and pick a ground — or
configure it in YAML:

```yaml
type: custom:wollongong-sportsground-card
entity: binary_sensor.cawley_park      # the ground's open/closed binary sensor
image: /local/grounds/cawley.jpg       # optional background image
```

| Option | Default | Description |
|---|---|---|
| `entity` | *(required)* | The ground's **binary_sensor** (on = open). |
| `image` | built-in photo | Background. Blank = the bundled ground photo (full) or the drawn pitch (compact); `field` = the drawn soccer pitch; `none` = your theme's card colours; or a URL (put files in `config/www/…` and reference them as `/local/…`). |
| `compact` | `false` | Shorter single-row card with a generated soccer-pitch background (no photo). |
| `name` | Entity name | Heading override. |
| `show_updated` | `true` | Show Council's "status last changed" time (hidden in compact). |
| `status_entity` | auto | The text **Status** sensor. Auto-discovered from the same device. |
| `updated_entity` | auto | The **Status last changed** sensor. Auto-discovered from the same device. |

The card auto-discovers the sibling **Status** and **Status last changed**
sensors from the same device, so normally you only set `entity`. It ships with a
default ground background photo, so it looks good out of the box; set `image` to
override it or `image: none` for your theme's card colours. The served card URL is
cache-busted per version, so upgrades are picked up without a manual
hard-refresh; you can confirm the `WOLLONGONG-SPORTSGROUND-CARD` version banner
in the browser console.

If the card ever fails to render, it says so on the card, and the error is in
the Home Assistant log (**Settings → System → Logs**, from the frontend).

## How it works

- All configured grounds share **one** coordinator. Each poll (every 15
  minutes) fetches the listing page once for every ground's status, plus each
  configured ground's detail page for its "status last changed" time.
- The page is server-rendered HTML; the integration parses it directly (no
  browser, no API key). If Council changes the page markup the entities go
  unavailable rather than reporting stale data.
- Council's site is behind Cloudflare, which blocks ordinary Python HTTP
  clients by their TLS fingerprint (returning `403`) regardless of the headers
  sent. The integration therefore fetches with
  [`curl_cffi`](https://pypi.org/project/curl_cffi/), which performs the TLS
  handshake as a real Chrome would. Home Assistant installs it automatically.
  Prebuilt wheels cover `amd64` and `aarch64` (HA OS VMs, Pi 4/5, most
  containers); on 32-bit `armv7` installs there is no wheel, so the dependency
  would have to compile from source.

## Notes

This is an unofficial project and is not affiliated with or endorsed by
Wollongong City Council. Always confirm play with your club or the ground's
official channels.
