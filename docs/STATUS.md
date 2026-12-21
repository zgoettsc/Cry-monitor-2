# Status

Last updated 2026-12-21.

## Built and checked

| Piece | State | How it was checked |
|---|---|---|
| Hub detection pipeline | Written | 22 automated tests, including synthetic cry / snore / sound-machine audio end to end |
| Hub API (pairing, rooms, graph, tags, review, training, settings) | Written | Automated tests |
| Firmware | Written | Compiles for ESP32-S3 |
| Browser installer page | Written | Not yet deployed (deploys on merge to main) |
| iPhone app | Written | Compile check in GitHub Actions |
| TestFlight workflow | Written | Not run yet: needs the three App Store Connect secrets |

## Not yet proven on real hardware

Nothing has run on the Pi, a monitor board, or a phone. Expect a round of
fixes at each first contact:

- **Monitor Bluetooth setup.** Uses Espressif's standard provisioning on both
  sides, but the pairing has not been tried on a real board.
- **Detection thresholds.** The 4 dB "something is happening" level and the
  baseline adoption timing were tuned on synthetic audio. A real room with a
  real sound machine will need adjusting, especially for quiet whimpers.
- **General sound model (YAMNet) on the Pi.** The download and the TFLite
  runtime install are scripted but untested on this Pi.
- **Push delivery.** The Apple push sender is written to spec; it needs a
  real key and a real phone.

## Not done yet

1. **Ready-made hub card image**: built by the "Hub card image" workflow, but
   never booted on a real Pi.
2. **Hub self-update** is scripted but untested on a real Pi.
3. **Break-through-silent alerts** (Apple "critical alerts"). Needs an
   entitlement Apple grants on request. Until then alerts are "time
   sensitive", which break through Focus if you allow Wren in the Focus
   settings.
4. **3D-printed enclosure** that snaps onto a USB wall cube.
5. **Android.** The hub API, push layer, Google sign-in and the monitor's
   Bluetooth setup are all platform-neutral, so an Android app is additive.
