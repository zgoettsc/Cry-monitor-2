# Wren (repo: CryMonitor)

A cry monitor that learns one room. A small plug-in monitor listens next to a
sound machine. A hub in the house learns what that sound machine sounds like,
notices anything that rises above it, works out what it was, and alerts your
iPhone only for the sounds you chose (crying and screaming by default). You
teach it from the phone by answering yes/no, or by highlighting a stretch of
the sound graph and tagging what it was.

## The pieces

| Folder | What it is |
|---|---|
| `firmware/` | Room monitor (ESP32-S3 + INMP441 mic). WiFi is set up from the app over Bluetooth; it finds the hub by itself and updates itself. |
| `hub/` | The hub (Raspberry Pi). Audio store, sound-machine baseline, detection, training, alerts, and the API the app uses. |
| `ios/` | Native iPhone app (SwiftUI). Sign in with Google, find and pair the hub, add monitors, graph, tag, review, settings. |
| `web/` | One page: installs the software on a brand-new monitor from Chrome over USB. |
| `docs/` | Setup steps and how it works. |

## How detection works

1. The monitor streams audio to the hub. The hub keeps the last 36 hours of
   audio and one line per second for the graph (kept 30 days).
2. For each room the hub tracks the steady background spectrum (the sound
   machine). Every half second it measures how many dB the sound rises above
   that baseline. Steady changes (machine turned up) are adopted as the new
   baseline within about 20 seconds; voices are never absorbed.
3. Anything above the baseline for a second becomes an **event** with a class:
   cry, scream, whimper, talking, moan, breathing, snore, cough, sound machine,
   other. Every event is logged; only the classes a room marks as alerts can
   notify anyone.
4. Until a room has its own model, classes come from a general audio model
   (YAMNet). Each tag you add is training data. The room's model is retrained
   as tags come in and scored honestly, by holding out whole nights.
5. New rooms start in **learning mode**: Wren records what it *would* have
   alerted on, so you can check it before trusting it.
6. Each person has their own sensitivity, minimum duration, tone, snooze, and
   time windows per room.

## Setting it up

See [docs/SETUP.md](docs/SETUP.md). No terminal is involved.

## Builds

Everything is built by GitHub Actions:

- **Hub tests**: on every hub change.
- **Firmware**: builds the monitor software, publishes it for over-the-air
  updates, and deploys the browser installer page.
- **iOS compile check**: on pull requests that touch the app.
- **iOS TestFlight**: on merge to `main` (or the "Run workflow" button).
  Needs the secrets `ASC_KEY_P8`, `ASC_KEY_ID`, `ASC_ISSUER_ID`.

## Secrets

Nothing secret is stored in this repo. The hub generates its own signing key;
the Apple push key and the Cloudflare tunnel token are entered in the app and
live only on the hub; WiFi details go from the phone to the monitor over
Bluetooth.

