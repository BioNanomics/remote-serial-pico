# Setup mode: giving a Pico a new WiFi network from a phone

A Pico joins the WiFi it was given when it was plugged into the Pi. If that
network goes away or its password changes, a Pico whose **security level**
allows it can start a small WiFi network of its own, with a page where you
give it a new network from a phone or laptop. No reflashing, no cable. This is
issue #41.

## Security levels

Each board gets a level when it is plugged into the Pi. It is set in the Pi's
`config.yaml`:

```yaml
PicoSecurity: high                      # every board (the default)
PicoSecurity.e6614103e75d242f: open     # one board differs
PicoSetupPasscode: pico-setup           # optional: the starting passcode for secure boards
```

| Level | When none of its networks works | Use it for |
| --- | --- | --- |
| `high` (default) | Keeps trying. Never offers a setup network. Fixed only by plugging it into the Pi again | Anything that can act: a door, a lock, the blinds |
| `secure` | Offers a setup network protected by a passcode | Devices where a nearby person changing the WiFi is a nuisance, not a danger |
| `open` | Offers an open setup network, and the page also shows the board's status | Read-only devices such as a thermometer |

A change in `config.yaml` reaches a board the next time it is plugged into the
Pi (USB deploy). Over-the-air updates never change a board's level or its saved
networks.

## What a board does at startup

1. It tries the network that last worked, then every other saved network,
   then the Pi's network from its `config.json`. Each try gives up after 20 s.
2. A `high` board keeps going round, waiting longer between rounds (up to
   30 s), and resets its radio after five failed tries, as it always has.
3. A `secure` or `open` board starts setup mode after three rounds where
   every network failed (about two minutes).
4. If nobody opens the setup page for 10 minutes, the board closes the setup
   network and restarts, which tries its networks again. So after a power
   cut, when the Picos start before the office WiFi is back, they reconnect by
   themselves once it returns.

Losing the **Pi** never starts setup mode and never erases WiFi settings. Only
failing to join WiFi does.

## Using the setup page

1. On a phone or laptop, join the WiFi network **`Pico-Setup-<last 6 characters
   of the board's serial>`**, e.g. `Pico-Setup-5d242f` for `e6614103e75d242f`.
   `remote-serial-pico status` on the Pi lists every board's serial.
   - `secure` board: the passcode is `PicoSetupPasscode` from `config.yaml`, or
     `pico-setup` if that is unset, until someone chooses a new one (step 3).
   - `open` board: no password.
2. Most phones open the setup page by themselves ("Sign in to network"). If
   yours does not, open **http://192.168.4.1/** in a browser. Use `http://`,
   not `https://`.
3. On a `secure` board still using the starting passcode, the page first asks
   you to choose a new one (8 to 63 characters). It is shown as you type (so a
   phone cannot swap in a "strong password" of its own) and once more after
   saving. The board keeps it, and it protects the setup network from the next
   time it starts. **Write it down**:
   the only way back from a forgotten passcode is plugging the board into the
   Pi and clearing its settings (below).
4. Enter the network name and password, or pick a saved network (leave the
   password empty to use the saved one), and press **Connect**.
5. The page shows progress. On success it shows the board's new address, and
   about 8 seconds later the setup network closes and the board goes back to
   work with the Pi. On failure (wrong password, network not found) it says
   so, and you can try again straight away.

A network is saved only once the board has actually joined it, so a typo never
replaces settings that worked. The board keeps up to five networks.

The page works without internet. It changes **only the WiFi**: never the
board's device key and never the Pi's address. Joining a network does not give
anyone control of the board: it still talks to nothing until a server proves
it holds the board's key.

## Over the USB cable

With the board plugged into a computer that has `mpremote`:

| To | Run |
| --- | --- |
| Start setup mode at the next start, without waiting for every network to fail | `mpremote exec "import wifi_store; wifi_store.request_setup()" reset` |
| Forget every network saved from the page, and the chosen passcode | `mpremote exec "import wifi_store; wifi_store.clear()" reset` |

Neither can be done over the network. A `high` board ignores the setup
request. Plugging a board into the Pi redeploys `config.json` (the Pi's network
and the level) but keeps the networks saved from the page. To start from
nothing, clear them as above.

Do not do this to a board the Pi is about to deploy: the Pi copies files to
any Pico plugged into it.

## Limits

- The setup network is 2.4 GHz only. While the board is trying a new network,
  its radio may move to that network's channel, and some phones briefly drop
  the setup network. The page reconnects by itself once the phone rejoins.
- Captive-portal pop-ups differ between phones. When none appears, use
  http://192.168.4.1/.
- HTTPS pages are not redirected (no browser accepts that); only plain HTTP is.
- The setup page itself is plain HTTP. On a `secure` board the WPA2 passcode
  protects it; on an `open` board, anyone nearby can see what is typed, so use
  `open` only where that does not matter.

## Settings in config.json

The deployer writes `SECURITY` and, for a `secure` board, `SETUP_PASSCODE`.
These optional ones can be added by hand for a test:

| Key | Default | Meaning |
| --- | --- | --- |
| `WIFI_ROUNDS_BEFORE_SETUP` | 3 | Rounds through every network that all fail before setup mode |
| `SETUP_TIMEOUT_S` | 600 | Seconds without anyone using the page before the board restarts |
| `SETUP_DONE_GRACE_S` | 8 | Seconds the setup network stays up after success, so the page can say so |
