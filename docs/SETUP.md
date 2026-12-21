# Setup

Everything here is clicking, not typing commands.

## 1. One-time: GitHub and Apple

1. **TestFlight secrets.** In this repo on GitHub: Settings › Secrets and
   variables › Actions › New repository secret. Add the same three you use in
   your other repos: `ASC_KEY_P8`, `ASC_KEY_ID`, `ASC_ISSUER_ID`.
2. **App record.** In App Store Connect: Apps › + › New App, platform iOS,
   bundle ID `com.goettsch.crymonitor`. If that bundle ID is not in the list
   yet, run the "iOS TestFlight" workflow once (it registers the ID and then
   fails at upload), then create the app and run it again.
3. **Run the build.** Actions › iOS TestFlight › Run workflow. About 15
   minutes later the build is in TestFlight.

## 2. The hub (Raspberry Pi 5)

1. Install **Raspberry Pi Imager** (version 2 or newer) on a computer.
2. In Imager's app options, change the content repository to a custom URL:
   `https://github.com/zgoettsc/Cry-monitor-2/releases/download/hub-image-latest/wren-imager.json`
3. Choose Raspberry Pi 5, then **Wren hub**, then your microSD card.
4. On the customisation step, enter your WiFi name and password (and any
   username and password it asks for; you will not need them again).
5. Write the card, put it in the Pi, plug the Pi in. The first start takes
   about 10 minutes while it installs itself. Then the app finds it.

After that, the app's Hub tab has an **Update hub software** button.

## 3. Each room monitor

1. On a computer, open the installer page in Chrome:
   https://crymonitor-64d96.web.app
2. Plug the board in by USB-C, press Install, wait a minute.
3. Plug it into the wall in the bedroom.
4. In the app: Hub › **Add a monitor**. Pick your WiFi, type the password,
   then choose its room.

## 4. In the app

1. Sign in with Google. The app finds the hub on your WiFi; tap it. The first
   person to pair becomes the owner. Others join with an invite code
   (Hub › People).
2. Rooms › + to add each bedroom.
3. Hub › **Set up alert delivery** (one-time Apple push key; steps are on the
   screen).
4. Optional: Hub › **Set up away-from-home access** for live listening and
   review while out.

## 5. Teaching it

- Leave rooms in learning mode for the first week or two.
- Each morning, open the room and use **Review**: yes/no on what it heard.
- For anything it missed or split wrongly, drag across it on the graph and tag it.
- Room settings show how the model is doing ("Real cries caught", "Alerts that
  were real"). When those look right, turn learning mode off.
