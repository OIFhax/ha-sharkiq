# Shark IQ for Home Assistant, with browser sign-in

A drop-in replacement for Home Assistant's built-in `sharkiq` integration that fixes signing in
and finds vacuums that Shark has moved to its newer device service.

The built-in integration sends your Shark password from Home Assistant on every start. Shark's
login service (Auth0) treats that as a bot, answers "Suspicious request requires verification"
and can lock the account. This version never handles the password. You sign in once on Shark's
own page in your browser, and Home Assistant keeps the refresh token that sign-in produces.

Shark is also moving accounts from the Ayla service, which the built-in integration talks to, to
a newer one. A moved account signs in fine but has no vacuums on Ayla. This version looks on both
services, so a moved vacuum shows up again, under the same serial number as before, which keeps
its existing entity and automations.

## What you get

For each vacuum:

- The vacuum entity, as in Home Assistant 2026.11.3: start, pause, stop, return to dock, locate
  and fan speed.
- A battery sensor, and a Wi-Fi signal sensor that is disabled until you enable it.
- On vacuums that report them (newer service only): whether the mop plate is attached, whether
  the robot's water tank is empty, and whether the dock's clean water tank is empty or its dirty
  water tank is full.
- Home Assistant's own **Clean area** action (`vacuum.clean_area`). Open the vacuum entity's
  settings and map its rooms to your areas once; after that you can clean by area, also by voice.
  If the robot's rooms change, Home Assistant asks you to review the mapping.
- The `sharkiq.clean_room` action, which takes room names and, on the newer service, a clean type
  (vacuum or mop) and the number of passes (1 or 2).
- A diagnostics download that leaves out serial numbers, the account and the sign-in token.

## Install

In HACS, choose **Custom repositories** from the menu, add
`https://github.com/OIFhax/ha-sharkiq` with the type **Integration**, then download
**Shark IQ (browser sign-in)**.

By hand: copy the `custom_components/sharkiq` folder into the `custom_components` folder of your
Home Assistant configuration directory (create `custom_components` if it does not exist).

Then:

1. Restart Home Assistant. A custom integration with the same name replaces the built-in one.
2. An existing Shark IQ entry now shows **Reauthentication required**. Open it and follow the
   sign-in steps. Without an existing entry, add **Shark IQ** under Settings > Devices & services.

The stored password of an existing entry is removed when the sign-in succeeds.

## Signing in

The sign-in step shows a link to Shark's login page and asks for the address the page redirects
to afterwards. That address starts with `com.sharkninja.shark://`, which only the phone app can
open, so a desktop browser appears to do nothing. Read it from the browser's developer tools:

1. In Chrome or Edge, click the sign-in link. Shark's login page opens in a new tab. Click it
   rather than retyping it: an altered address makes Shark show "Oops!, something went wrong".
2. Before signing in, open developer tools (⌥⌘I on macOS or F12 on Windows), select
   **Network**, and enable **Preserve log**.
3. Sign in to Shark, then select the last `resume` request. Copy the complete
   **Location** response header beginning with `com.sharkninja.shark://` and paste it
   directly into Home Assistant. The one-time address includes the code and state for this
   sign-in. Keep it private and use it within a few minutes.

You need to do this again only when Shark revokes the session, such as after a password change.

### Without the developer tools, on Windows

`tools/shark_signin_helper.py` gets the address for you. It needs Python on the PC you browse
with, which does not have to be the machine Home Assistant runs on.

1. Run `shark_signin_helper.py`. A small window says it is waiting.
2. In Home Assistant, click the sign-in link and sign in to Shark.
3. The browser asks whether to open Python. Click **Open**.
4. The helper shows the address and has copied it. Paste it into Home Assistant.

While it runs, the helper adds one per-user registry entry so that Windows passes
`com.sharkninja.shark://` addresses to it, and removes the entry when it closes.

## Limits

- Requires Home Assistant 2026.10 or newer.
- Shark replaces the refresh token every time it is used, and Home Assistant stores the new one.
  Restoring an old backup can therefore bring back a token that no longer works; sign in again.
- A vacuum on the newer service is checked every 30 seconds while it is working or was just given
  a command, and every 2 minutes while it sits on its dock, so a run started from the Shark app
  can take up to 2 minutes to show.
- On the newer service, tested on one model (UR2850ZEUS, a vacuum and mop). On it, locate, start,
  pause, return to dock, fan speed, vacuuming a room, the sensors and the reported states were
  checked against the real robot. Mopping a room, making two passes and the Clean area action
  were not.
- Start tells the robot to begin its own default run. A vacuum and mop model with its mop plate
  attached mops. Its dock first fills the water tank, which can take a few minutes, during which
  the vacuum still shows as docked. A return or stop sent during that preparation did not cancel
  the run; send it again once the vacuum shows as cleaning.
- The Clean area action always vacuums. Use `sharkiq.clean_room` to mop rooms.
- Maps are not shown.
- Uninstall by deleting `custom_components/sharkiq` and restarting.

## Tests

From a Python 3.14 virtual environment at the repository root, run

    python -m pip install pytest-homeassistant==2026.12.0
    python -m pytest --disable-socket --allow-unix-socket

The tests use simulated accounts and devices.

## Where this comes from

This fork carries the browser sign-in changes from [An-nym-us/ha-sharkiq](https://github.com/An-nym-us/ha-sharkiq) and validates the complete callback against the region and sign-in attempt.

The integration is Home Assistant's own `sharkiq` integration (Apache 2.0, see `LICENSE`), changed
as described above.

The library that talks to Shark is vendored in `custom_components/sharkiq/sharkiq_lib`. It is the
[`sharkiq`](https://github.com/sharkiqlibs/sharkiq) library (MIT, see the `LICENSE` there) with the
browser sign-in and the newer device service added; those changes are on the
`fix/browser-login-auth` branch of <https://github.com/An-nym-us/sharkiq>. What is known about the
newer service comes from the [`shark2mqtt`](https://github.com/CamSoper/shark2mqtt) project and
from an unmerged contribution to `sharkiq`, both MIT licensed.

This is not made or endorsed by SharkNinja or by the Home Assistant project.
