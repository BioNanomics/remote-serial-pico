# When the WiFi password changes

Every Pico keeps the WiFi name, the WiFi password and the Pi's address in its
own `config.json`, written there over USB by the deployer. When the WiFi
password changes, the Pi and every Pico lose the network at once, and nothing
can reach them over the network to fix it. This page is the way back.

A board whose security level is `secure` or `open` can instead be given the
new password from a phone, through its own setup network: see
[Setup mode](setup-portal.md). `high` boards, the default, need the steps below.

Placeholders used below: `<wifi-name>`, `<pi-address>` (the Pi's usual address
on the WiFi), `<connection-name>` (the Pi's WiFi profile in NetworkManager).
Never put the real values or any password in this repository.

## Signs

- The serial ports stop answering; Node-RED (or whatever uses the ports) gets
  nothing back.
- `ping <pi-address>` gets no reply, even after a restart of the Pi.
- A Pico's LED blinks all the time.

What the Pico LED means:

| LED | Meaning |
| --- | --- |
| blinking | trying to join the WiFi |
| off | on the WiFi, trying to reach the Pi (retries every few seconds) |
| steady | connected to the Pi |

## 1. Reach the Pi over a cable

The Pi's WiFi is down, so connect to it directly. A Mac is used here; any
computer that can share its connection over Ethernet works.

1. Mac → USB-C Ethernet adapter → Ethernet cable → the Pi's Ethernet port.
   Leave the Pi on its own power supply.
2. On the Mac: System Settings → General → Sharing → ⓘ next to **Internet
   Sharing** → share from **Wi-Fi** to the Ethernet adapter → turn it on.
3. After a minute, find the address the Mac gave the Pi (usually
   `192.168.2.x`):
   ```
   grep -A1 -i raspberrypi /var/db/dhcpd_leases
   ```
4. `ssh <user>@<that address>`. If ssh says the host key is already known
   under the Pi's usual name or address, that confirms it is the same Pi.

## 2. Give the Pi the new password

```
nmcli dev                         # wlan0 "disconnected" confirms the problem
nmcli con show                    # the line with TYPE wifi is <connection-name>
 sudo nmcli con mod <connection-name> wifi-sec.psk 'NEW-PASSWORD'
sudo nmcli con up <connection-name>
nmcli dev                         # wlan0 "connected"
```

- Start the `mod` line with a space: with Debian's default bash settings that
  keeps the password out of the shell history.
- Type the password rather than pasting it. Pasting into some terminals adds
  invisible characters (`^[[200~`) that end up in the password.
- Raspberry Pi Imager names the WiFi profile `preconfigured`.

Check from the computer that `ping <pi-address>` answers again. Then **unplug
the Ethernet cable and turn Internet Sharing off before doing the Picos**: with
the cable in, the Pi can work out the wrong address to hand to the boards.

## 3. Update every Pico

The Picos can only be changed over USB. For each board:

1. Take a photo of the board and its wiring, so it goes back the same way.
2. Hold the board still and swap its power cable for a **USB data cable** to
   the Pi. Many phone-charger cables carry power only: the board's LED keeps
   blinking but the Pi does not see it. Check with `lsusb`: a working cable
   shows `2e8a:0005 MicroPython Board`.
3. Wait for the deployer, then put the board back on its own power (below).
4. Within about a minute the LED goes blinking → off → steady. On the Pi:
   ```
   sudo ss -tn | grep 50000         # one line per connected board
   ```

### On the current install (`/opt/remote-serial-pico`)

The deployer reads the WiFi name and password from NetworkManager and the
address from `config.yaml`, so step 2 above is all it needs. It writes the
board's `config.json`, copies it and restarts the board by itself. Watch it
with:
```
tail -f /opt/remote-serial-pico/log/deployer.log
```
until `Pico hard reset; main.py is starting`, then move the board back to its
own power. `remote-serial-pico status` shows it connected again.

### On installs older than #33 (`/home/project`)

The deployer from before #33 needs more care:

- It finds the WiFi name with `iwgetid`, which current Raspberry Pi OS images do
  not include, and keeps whatever its template already holds. If that template
  has placeholders, the board receives a `config.json` with no WiFi name and
  blinks forever. Check the template **before** each board:
  ```
  grep -E "SSID|IP_ADDRESS" /home/project/remote-serial-pico/src/pico/config.json
  ```
  It must show `<wifi-name>` and `<pi-address>`. If not, edit only the text
  between the quotes (`nano <file>`; save with control-O, Enter; quit with
  control-X), confirm the password line is the new one, and check the file
  still parses:
  ```
  python3 -m json.tool /home/project/remote-serial-pico/src/pico/config.json > /dev/null && echo VALID
  ```
- It logs `Pico Scripts deployed :)` to `/tmp/deployer.log` even when the copy
  failed, so also check the LED and `ss` afterwards.
- It does not restart the board. Moving the board back to its own power is what
  starts it with the new settings; until then it sits stopped and cannot
  connect.
- `/home/project/<name>` links stay in place when a board drops off, so they do
  not show whether a board is connected; `ss` does.
