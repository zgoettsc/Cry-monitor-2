# Wiring: INMP441 microphone → ESP32-S3

Each ESP32-S3 node has exactly one INMP441 microphone. You will build three
of these (one per child's room, plus a spare).

## Parts for one node

- 1 × ESP32-S3 DevKitC (Lonely Binary, 16MB flash / 8MB PSRAM)
- 1 × INMP441 MEMS breakout (AITRIP, 6-pin header)
- 6 × Dupont female-to-female jumper wires
- 1 × USB-C cable (any phone charger cable works)

## Step 1 — Solder the header onto the INMP441

The INMP441 board ships with an unsoldered 6-pin header. Solder the header so
the **pins point down through the board** — this lets the board sit flat on
a breadboard or be mounted in a small case with jumpers going up.

If you're new to soldering: flux the pads, heat the pad and pin simultaneously
with a clean iron at ~325°C, feed in lead-free solder for ~1 second, remove
heat. The joint should look like a shiny cone. Redo dull or blobby joints.

## Step 2 — Pinout

```
  INMP441                    ESP32-S3 DevKitC
  -------                    ----------------
   VDD   ---- 3.3V  -------->  3V3  pin
   GND   ---- GND   -------->  GND  pin
   L/R   ---- GND   -------->  GND  pin      (ties mic to LEFT channel)
   WS    ---- GPIO 5  ------>  IO5  pin
   SCK   ---- GPIO 4  ------>  IO4  pin
   SD    ---- GPIO 2  ------>  IO2  pin
```

**⚠️ Do NOT connect VDD to 5V. The INMP441 is 3.3V only.** Connecting to 5V
will destroy the microphone.

The `L/R` pin selects which stereo channel the mic outputs on. Tying it to
GND makes it the LEFT channel, which matches what the firmware expects. If
you tie it to 3.3V (right channel) and leave the firmware at
`I2S_CHANNEL_FMT_ONLY_LEFT`, you'll get silence.

## ASCII diagram

```
     INMP441                              ESP32-S3
    +---------+                      +----------------+
    |  VDD  o-|---- red   -----------|o 3V3           |
    |  GND  o-|---- black -----------|o GND           |
    |  SD   o-|---- yellow ----------|o IO2           |
    |  SCK  o-|---- green  ----------|o IO4           |
    |  WS   o-|---- blue   ----------|o IO5           |
    |  L/R  o-|---- black (short) ---|o GND           |
    +---------+                      +----------------+
```

## Step 3 — Visual check before power on

Before plugging in USB:

- [ ] VDD is on 3.3V (NOT 5V)
- [ ] GND is on a GND pin
- [ ] L/R is tied to GND
- [ ] WS, SCK, SD are on IO5, IO4, IO2 respectively
- [ ] No stray strands of wire bridging pins
- [ ] No solder blobs connecting adjacent pads on the INMP441

## Step 4 — Verify with the validation firmware

After you flash `firmware/` in `validation` mode (see
[../docs/SETUP.md](SETUP.md)), the serial monitor at 115200 baud should
print a live dBFS meter. Normal quiet room = -55 to -45 dBFS. Speaking into
the mic = -25 to -10 dBFS. If you see flat `-120.0 dBFS` regardless of noise,
re-check the wiring (especially SD and L/R).

## Changing the GPIOs

The GPIOs above are defaults only. If you need different pins (conflicts with
a board LED, for example), edit `firmware/include/config.h`:

```c
#define I2S_WS_PIN   5
#define I2S_SCK_PIN  4
#define I2S_SD_PIN   2
```

Rebuild and reflash. No other code changes are needed.

## Per-room labeling

Each ESP32 is physically identical but has a unique `ROOM_ID` in its firmware.
Label the case with a permanent marker or tape so you know which is which:

- Each monitor is assigned to a room in the app (Hub › Monitors).
- Node 3 → spare

`ROOM_ID` strings here are just unique identifiers. The child name, camera
app, display name — all of that is set in the CryMonitor app during
onboarding and can be edited there. The ESP32 just needs a unique string
per node so the Pi can keep the audio streams separate.
