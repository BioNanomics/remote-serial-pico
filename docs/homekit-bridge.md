# Home app bridge for the blinds

The Pi can show the MechoNet blinds in the Apple Home app, with no Node-RED in
between. One small program, `src/pi/blinds_bridge.py`, presents itself to the
Home app as a bridge named **Blinds** with one window covering per blind. A move
in the Home app becomes a MechoNet command written into the blinds board's port,
and PtyServer and the Pico carry it to the blinds controller (MNI card):

```
iPhone Home app ──WiFi──> blinds bridge (Pi) ──> <root>/ports/<board> ──> PtyServer ──TLS──> Pico ──RS232──> MNI card
```

## Turn it on

List the board and the blinds in `<root>/config.yaml`, then run the installer:

```yaml
BlindsBoard: Blinds_pico        # the board's name in the serial map, or its serial
Blind.Drew: 20                  # one line per blind: Home app name: blind number
Blind.Conference East: 04
```

```bash
sudo remote-serial-pico install
sudo remote-serial-pico doctor      # "blinds bridge library" and "blinds bridge running" OK
```

`install` installs the HomeKit library (HAP-python, pinned) into the venv, writes
`/etc/systemd/system/blinds-bridge.service`, and starts it. Taking `BlindsBoard`
out of `config.yaml` and running `install` again stops and removes the service.

Optional settings: `BlindsBridgePort` (default 51826), `BlindsTravelSeconds`
(how long the Home app shows a blind moving, default 20) and
`BlindsRefreshMinutes` (see [Blinds rolling up on their own](#blinds-rolling-up-on-their-own)).

## Pair it with the Home app

Pair it straight after installing. Until it is paired, anyone on the network who
has the setup code can add it.

1. Find the setup code:
   ```bash
   sudo journalctl -u blinds-bridge.service | grep "setup code"
   ```
2. On an iPhone on the same WiFi: **Home** → **+** → **Add Accessory** →
   **More options…** → **Blinds** → **Add Anyway** (it is not an Apple-certified
   accessory) → enter the setup code.
3. The person pairing must be allowed to add accessories to that Home (its owner
   or an admin).

Once paired, the bridge accepts no new pairing; everyone in the Home sees the
blinds through it. For the people who use the blinds (inviting them, finding
and moving a blind, automations), see [docs/home-app-setup.md](home-app-setup.md). To keep the Home screen tidy, put the blinds in one room
(Home Settings → Rooms), or group them (a blind's settings → **Group with Other
Accessories**). A group tile moves every blind in it at once.

## Add, rename or remove a blind

Edit the `Blind.` lines and restart the bridge:

```bash
sudo systemctl restart blinds-bridge.service
```

The Home app knows each blind by its **number**, so reordering lines or changing
a name keeps its room and settings; changing a number makes it a new blind.
No new pairing is needed.

A name changed here reaches only blinds the Home app has not seen yet: once a
blind has been added, the Home app keeps its own name for it. Rename it there
too (long-press the blind → settings → its name).

## What the bridge sends

```
#255.<blind>.255.A=<level>\r      level: DN, G3, G2, G1, UP
```

A Home app position goes to the nearest level (0 % DN, 25 % G3, 50 % G2,
75 % G1, 100 % UP), the same mapping Raj's Node-RED flow used.

Only **"A"** commands: on the bench (2026-12-17) a blind that had been sent an
"A" command ignored "B" commands afterwards, so mixing the two leaves blinds
that do not respond. Anything else that sends commands to these blinds should
use "A" as well.

The MNI card sends no reply to either form, so the bridge cannot read where a
blind is. It shows each blind at the level it was last sent (kept across
restarts in `blinds-positions.json` next to the pairing file). A blind moved by
a wall switch is not seen.

## Troubleshooting

| What you see | What it means |
|---|---|
| **Blinds** does not appear under More options | The iPhone is not on the Pi's network, or the bridge is not running: `systemctl status blinds-bridge.service`. Networks that block multicast (mDNS) between devices hide it too |
| A blind shows **No Response** after a move | The bridge could not open the board's port: the Pico is not connected. `remote-serial-pico status`, then `sudo journalctl -u blinds-bridge.service -n 30` |
| The Home app shows a blind moved, the blind did not | The command went out but the card ignored it: check the blind number, and that nothing sent it "B" commands. `grep "command to" <root>/data/ptyserver.log` shows every command |
| Every blind shows closed after installing | Expected: the bridge has not sent them anything yet |
| Need to pair again (lost the Home, new phone owner) | Remove **Blinds** from the Home app, then on the Pi: `sudo systemctl stop blinds-bridge.service`, delete `blinds-bridge.state` in the data directory, start it again and pair with the new setup code from the journal |

## Blinds rolling up on their own

Mecho support told Raj (2024) that blinds driven by "A" commands roll up every
hour unless the commands are repeated. If that happens, set
`BlindsRefreshMinutes: 50` and restart the bridge: it then resends every blind's
last level every 50 minutes. It is off by default because the bench has not
shown the roll-up.

## Security

- The pairing file (`blinds-bridge.state`, data directory) holds the bridge's
  private key. The service writes it 0600 as the service user; `doctor` checks.
- The bridge listens on TCP 51826 on the Pi's network for the Home app;
  HomeKit encrypts and authenticates that traffic itself.
- It runs as the service user with a read-only file system except the data
  directory, like PtyServer.
