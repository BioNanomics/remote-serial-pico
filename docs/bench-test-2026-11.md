# Hardware bench test of `main`, 30 Nov – 1 Dec 2026

Part of #19 and stage 1 of #31 (manual rig). Tested commit: `main` at
`4148af8` ("CI: run the test suites on every PR, and a real install in a
systemd container (#32)"). PRs #33–#36 were **not** part of this run.

`main` was put through every test below. Where it failed, the branch that
adds this report (`fix/19-pico-wifi-recovery`) fixes it, and the whole list
was then run again on the same rig with that branch; see
[Fixes](#fixes) and [Full run on the fix branch](#full-run-on-the-fix-branch).

**Summary.** `main` installs, provisions and auto-flashes boards correctly,
but on real hardware a board could not reach the Pi on the office WiFi, did
not recover on its own from a watchdog reset or a power cut, lost every byte
from 0x80 to 0xFF in both directions, and truncated any command longer than
289 bytes. With the fixes, every test passes.

## Setup

| Item | Details |
| --- | --- |
| Pi | Raspberry Pi 4 Model B Rev 1.1, freshly imaged with Raspberry Pi OS Lite (64-bit, trixie) 2026-10-06, kernel 6.18.50, Node v20.19.2, its own power supply (no under-voltage: `throttled=0x0`) |
| Picos | Two Pico W boards: serial `e6616408436d982b` ("board A"), and serial `e6614103e75d242f` ("board B", reflashed by the Pi) |
| MicroPython | v1.29.0 `RPI_PICO_W.uf2` (sha256 starts `f918c0a0`, matches the pinned value) |
| Install | `npm pack` of `main` copied to the Pi, `sudo npm i -g <tarball>`, then `sudo REMOTE_SERIAL_PICO_BRANCH=main remote-serial-pico i` |
| Networks tried | 1. phone hotspot (2.4 GHz, channel 6); 2. a Pi-hosted access point ("PicoNet", NetworkManager, channel 6, then channel 1); 3. the office WiFi (`mieweb-corp`), where the laptop, the Pi and the Pico all ended up |
| Serial device | A jumper wire from GP4 (UART1 TX) to GP5 (UART1 RX) on the Pico, so every byte the Pico writes to the UART comes straight back. A loopback script on the Pi opens the Pico's pty in raw mode, writes a payload and compares what comes back |
| Not available | SD mux, power relay, switchable hub (see #31). Power cuts were done by pulling the Pi's power cable by hand |

## Software tests on `main`

| ID | Test | Result |
| --- | --- | --- |
| S1 | `npm test` | ✅ 75 passed, 0 failed |
| S2 | Python unit tests, `src/pi` | ✅ 43 passed |
| S3 | Python unit tests, `src/pico` | ✅ 72 passed |
| S4 | `test/install/run.sh` (Debian trixie systemd container) | ✅ 26 PASS, 0 FAIL, 3 KNOWN (review S2 ownership; 0x80–0xFF pty transparency, after install and after reboot) |

## Hardware tests on `main`

### Pi install

| ID | Test | Steps | Expected | Result |
| --- | --- | --- | --- | --- |
| H1 | Fresh install | Install prerequisites (`nodejs npm build-essential python3 python3-venv python3-pip git`), install the package, run `remote-serial-pico i` | Every step completes | ✅ 8 changes: project dir, rshell venv, checkout of `main`, `npm install`, `config.yaml`, firmware cache, udev rules, systemd service |
| H2 | Doctor | `remote-serial-pico doctor` | All checks OK, exit 0 | ✅ 16/16 OK, "All good." |
| H3 | Status | `remote-serial-pico status` | Service active, listening on 50000 | ✅ active (enabled at boot), listening on 50000 |
| H4 | Idempotent reinstall | Run `remote-serial-pico i` again | `0 change(s)` | ✅ 0 change(s) |
| H5 | Service survives a reboot | Reboot the Pi | Service comes back, listening | ✅ active and listening after reboot |

### Pico provisioning

| ID | Test | Steps | Expected | Result |
| --- | --- | --- | --- | --- |
| H6 | Deploy to a board that already runs MicroPython | Plug board A into the Pi | Deployer writes `config.json` with the Pi's WiFi and address, copies the scripts, resets the board | ✅ about 40 s every time; WiFi name and password read from NetworkManager (`via nmcli`); address taken from the Pi's WiFi interface |
| H7 | Auto-flash a board in BOOTSEL | Copy the UF2 to `/home/project/firmware/`, create `autoflash-enabled`, hold BOOTSEL and plug in board B | Flasher writes MicroPython, then the deployer provisions the board | ✅ UF2 written in 12 s, deploy followed automatically |
| H8 | Deployer on a board with unknown contents | Plug board B in normally before flashing | Deploy fails cleanly and is logged | ✅ rshell copy failed, logged "Pico scripts NOT deployed"; BOOTSEL + auto-flash then fixed it |
| H9 | Deployer follows the Pi's network | Move the Pi between networks, redeploy | `config.json` carries the network the Pi is on now | ✅ phone hotspot → PicoNet → `mieweb-corp`, each picked up with no config change |

### Pico connection

| ID | Test | Network | Result |
| --- | --- | --- | --- |
| H10 | Pico registers with PtyServer | Phone hotspot, channel 6 | ❌ joins WiFi and gets an address, TCP to the Pi times out (finding 1) |
| H11 | Pico registers with PtyServer | PicoNet, channel 6 | ❌ joins and gets a DHCP lease; the Pi's SYN-ACKs never reach the Pico (findings 1 and 4) |
| H12 | Pico registers with PtyServer | PicoNet, channel 1 (board B, clean boot) | ✅ registered; port `/home/project/e6614103e75d242f -> /dev/pts/0` created |
| H13 | Pico registers with PtyServer | `mieweb-corp`, `main` unchanged | ❌ Pico gets an office address, but it is unreachable (no ARP reply, no packets at the Pi) (finding 1) |
| H14 | Pico registers with PtyServer | `mieweb-corp`, WiFi power saving turned off after the join and a clean boot | ✅ registered; heartbeats `PING`/`PONG` continuing |
| H15 | Laptop reaches the Pi | `mieweb-corp` (Pi on 5 GHz, then forced to 2.4 GHz) | ✅ ping, SSH and TCP 50000 all reachable on both bands |
| H16 | Firmware identity in the log | Any registration | ✅ log shows serial, `firmware 1.0.0` and the hash |

### Recovery and kill switch (all on `mieweb-corp`)

| ID | Test | Steps | Expected | Result |
| --- | --- | --- | --- | --- |
| H17 | Server restart | `systemctl stop ptyserver`, wait 20 s, start it | Pico reconnects on its own | ✅ re-registered 14 s after the server came back |
| H18 | Watchdog recovery | Stop `main.py` mid-run (Ctrl-C over USB, so the main loop stops feeding the watchdog) with `99-pico.rules` paused | Board resets itself and reconnects | ✅ reset after 8.3–9.5 s (two runs); re-registered within about 45 s |
| H19 | Watchdog recovery, normal udev rules | Same as H18 with `99-pico.rules` active | Board resets and reconnects | ❌ the reset re-enumerates USB, the deployer copies the files again and soft-resets, and the Pico then stays at `ETIMEDOUT` (findings 2 and 3) |
| H20 | Power cut | Pull the Pi's power for 10 s with the Pico plugged in, restore it | Pi rejoins WiFi, service starts, Pico reconnects | ⚠️ Pi side ✅ (back on `mieweb-corp`, service active and listening, no help needed). Pico ❌: at boot udev re-ran the deployer, its soft reset left the Pico's WiFi unusable, and it never registered (findings 2 and 3) |
| H21 | Kill switch off | Remove `autoflash-enabled`, plug a board in holding BOOTSEL | Board is not flashed | ✅ logged "Auto-flash disabled, skipping /dev/sda1"; nothing written |

Recovering from H19 and H20 took a clean boot with `99-pico.rules` paused,
after which the board registered normally.

### Byte-exact relay (GP4–GP5 loopback)

Path: pty on the Pi → PtyServer → TCP → Pico → UART TX (GP4) → wire → UART
RX (GP5) → Pico → TCP → PtyServer → pty. The relay code is the same in `main`
and the fix branch except for the changes listed under [Fixes](#fixes); these
runs used the fix branch's power-saving change so the board could connect at
all on `mieweb-corp`.

| ID | Payload | Result on `main` |
| --- | --- | --- |
| L1 | ASCII text `hello blinds\r\n` | ✅ |
| L2 | MechoNet-style command `#1,1,MOVE,50\r` | ✅ |
| L3 | `PING` | ✅ |
| L4 | Protocol marker `7e 7e 01 7e` | ✅ |
| L5 | Invalid UTF-8 `ff fe c3 28 a0 a1` | ❌ every byte ≥ 0x80 came back as `c3 bd` (finding 9) |
| L6 | Bytes 0x00–0x7F | ✅ |
| L7 | Bytes 0x80–0xFF | ❌ 128 sent, 256 back, all `c3 bd` (finding 9) |
| L8 | All 256 byte values | ❌ first difference at byte 128 (finding 9) |
| L9 | 1 KB random bytes | ❌ 412 of 1024 back (findings 9 and 10) |
| L10 | ASCII bursts of 64 / 256 / 512 / 1024 / 4096 bytes | ❌ 64 and 256 exact; 512 and up cut at 288–289 bytes (finding 10) |

## Findings

1. **WiFi power saving on the Pico loses traffic sent to it.** On the
   phone hotspot, on PicoNet channel 6 and on `mieweb-corp`, the Pico joined
   and could send, but missed unicast frames addressed to it. A capture showed
   the Pico's SYN arriving at the Pi and the Pi's SYN-ACK retransmitted five
   times without an answer. Turning power saving off (`pm=0xa11140`) **after**
   the join made it work on `mieweb-corp` (H14). An earlier try that set it
   before `wlan.connect()` was inconclusive, because that board was also
   hitting finding 2.

2. **The deployer's soft reset can leave the WiFi chip dead.** After copying
   the files, `reset_pico()` sent Ctrl-D (soft reset). Several times
   afterwards the board printed `[CYW43] core not in reset`, `HT not ready`,
   `Failed to start CYW43` or `EPERM`, then hung with no output and no watchdog
   reset. A full unplug cleared it.

3. **Restart loop between the board and the deployer.** When `main.py`
   gives up on the radio it calls `machine.reset()`. That re-enumerates USB,
   the udev rule fires, and the deployer copies everything again and
   soft-resets, which can trigger finding 2 again. The same happens after a
   watchdog reset (H19) and at every Pi boot, when udev replays the "add" event
   for the plugged-in board (H20). So on `main` a Pico does not survive a
   watchdog reset or a power cut on its own.

4. **Busy 2.4 GHz channels in the office.** The office access points are at
   full strength on channels 6 and 11. A Pi-hosted access point on channel 6
   failed (H11), and the same setup on channel 1 worked (H12). If PicoNet is
   kept as a fallback, it should default to a quiet channel. (Not changed in
   code: nothing in the repo creates PicoNet.)

5. **Office WiFi no longer blocks client-to-client traffic for the laptop and
   Pi.** In September, packet captures showed the office WiFi isolating
   wireless clients. Now the laptop reaches the Pi on both bands (H15), and
   with finding 1 fixed the Pico does too (H14). So the "everything on
   `mieweb-corp`" layout works.

6. **Deployer writes `config.json` into the git checkout.** `git status` on
   the Pi shows `src/pico/config.json` modified after each deploy. This is the
   known review item S3, already fixed in PR #33.

7. **Pi OS notes for a client-mode Pi on a phone hotspot.** A fresh image
   needed WiFi unblocked (`rfkill`, regulatory domain `US`) and
   `brcmfmac.feature_disable=0x82000` on the kernel command line before the
   Pi 4 would finish the WPA2 handshake with an iPhone hotspot. Neither is
   needed on `mieweb-corp` or when the Pi is the access point.

8. **The watchdog resets the board in the middle of a deploy.** `main.py`
   armed the watchdog as soon as it started. rshell interrupts `main.py` to
   copy files, which takes about 40 s, and the RP2040 watchdog cannot be
   stopped, so it reset the board after about 9 s: "Error during transfer …
   Pico scripts NOT deployed". Each reset re-enumerated the board and the
   deployer tried again; after a re-flash it took four attempts. Whether an
   attempt survived came down to timing.

9. **Bytes 0x80–0xFF are corrupted on the Pi, in both directions.**
   PtyServer opened its ptys with node-pty's default `utf8` encoding. Reading,
   each byte ≥ 0x80 from the client was decoded to U+FFFD and sent to the Pico
   as `0xFD`; writing, each byte ≥ 0x80 from the Pico was turned into a
   two-byte UTF-8 sequence. A loopback returned `c3 bd` for every such byte
   (L5, L7–L9). This is the "pty is not byte-transparent for 0x80–0xFF" item
   from the #19 review, which `test/install/run.sh` already reported as KNOWN.
   The Pico side relays these bytes correctly.

10. **Commands longer than 289 bytes are cut short on the Pico.**
    `uart1.write()` with the default `timeout=0` only accepts what fits in the
    256-byte TX buffer plus the 32-byte FIFO and returns that count; `main.py`
    ignored it, so the rest of every longer DATA payload was dropped. Every
    loopback burst came back cut at 288–289 bytes (L10). `print(uart1)` on the
    board confirmed `txbuf=256, timeout=0`. Real MechoNet commands are much
    shorter, but nothing guaranteed it.

11. **Intermittent "refused registration" simulation failure.** While adding
    tests, `firmware.sim.test.js` "a refused registration is not retried in a
    tight loop" failed in 2 of 4 runs: the board reconnected within a second
    instead of waiting 30 s. `main.py` checked `POLLHUP` before `POLLIN`, so
    when the Pi wrote the refusal and closed at once, the board could see the
    hangup first and throw the refusal away. Seen in simulation only; the same
    fix is already in PR #34.

## Fixes

All on branch `fix/19-pico-wifi-recovery`, based on `main` at `4148af8`.

| Finding | File | Change |
| --- | --- | --- |
| 1 | `src/pico/main.py` | After a successful join, `wlan.config(pm=WLAN.PM_NONE)` (falls back to `0xa11140`), logged as `[WiFi] Power saving off (pm=0xa11140)` |
| 2 | `src/pi/PicoScriptDeployer.py` | `reset_pico()` sends Ctrl-C then `machine.reset()` instead of Ctrl-D |
| 3 | `src/pi/PicoScriptDeployer.py` | Records a SHA-256 of the deployed bundle (`main.py`, `net_util.py`, `frame.py`, `config.json`) per board serial in `/var/lib/remote-serial-pico/deployed/<serial>` and leaves the board alone when nothing changed. The record is removed before copying and after a failed reset, so a failure is retried on the next plug-in. Delete the record to force a deploy |
| 3 | `src/pi/PicoFirmwareFlasher.py` | Clears all deploy records after a successful flash, because a freshly flashed board must get `main.py` again |
| 8 | `src/pico/main.py` | Waits `BOOT_GRACE_S` (default 5 s, overridable in `config.json`) before arming the watchdog |
| 9 | `src/pi/PtyServer.js` | `pty.open({ encoding: null })`, and Buffers written to the pty as they are |
| 10 | `src/pico/main.py` | `uart_write_all()` loops until every byte is queued, feeding the watchdog; UART1 gets `txbuf=4096, rxbuf=4096` |
| 11 | `src/pico/main.py` | Read `POLLIN` before acting on `POLLHUP`/`POLLERR`, and drain what is still buffered before giving up |

Also changed:

- `README.md`: two troubleshooting rows (a replug that is skipped on purpose,
  and a single "NOT deployed" followed by success).
- `test/install/run.sh`: the 0x80–0xFF check is a real check now instead of a
  KNOWN item, so a regression fails the run.
- Simulator (`tools/pico_sim/`): `WLAN.config()` and the `PM_*` constants;
  `UART.write()` can take only part of a write (`PICO_SIM_UART_TX_MAX`), like
  the real board; the generated `config.json` sets `BOOT_GRACE_S: 0`.

Tests added: 8 for the skip logic and the hard reset
(`test_PicoScriptDeployer.py`), 3 for clearing records after a flash
(`test_PicoFirmwareFlasher.py`), and 2 firmware simulation tests
(`firmware.sim.test.js`): power saving is turned off, and a 1000-byte
command reaches the UART whole when each write only takes 100 bytes. The
second one fails against the old `uart1.write(value)`.

## Full run on the fix branch

### Automated

| Suite | `main` | Fix branch |
| --- | --- | --- |
| `npm test` | 75 passed | ✅ 77 passed, 0 failed |
| Python, `src/pi` | 43 passed | ✅ 54 passed |
| Python, `src/pico` | 72 passed | ✅ 72 passed |
| `main.py` compiles under the MicroPython 1.29 Unix port | ✅ | ✅ |
| `test/install/run.sh` | 26 PASS, 3 KNOWN | ✅ 28 PASS, 0 FAIL, 1 KNOWN (review S2 ownership, fixed in PR #33); "pty is byte-transparent for 0x80-0xFF" passes after install and after reboot |
| Refusal simulation test, repeated | 2 of 4 runs failed | ✅ 6 of 6 passed |

### On the bench (all on `mieweb-corp`, board B, loopback wire fitted)

The fix branch's files were copied into the Pi's checkout over SSH (the
branch is not on GitHub yet, so the installer could not clone it).

| ID | Test | On `main` | On the fix branch |
| --- | --- | --- | --- |
| R1 | Plug-in deploy (udev "add") | ❌ never reached the Pi (H13) | ✅ copy, hard reset, re-enumeration skipped ("already has these files and settings; leaving it alone"), registered 18 s after the reset |
| R2 | `doctor` | ✅ | ✅ "All good.", no under-voltage |
| R3 | Server restart (H17) | ✅ 14 s | ✅ re-registered 1 s after the restart; loopback 9/9 afterwards |
| R4 | Watchdog recovery with the normal udev rules (H19) | ❌ never reconnected | ✅ reset after 9.6 s, deploy skipped, registered 23 s later; loopback 9/9 afterwards |
| R5 | Power cut of the Pi with the Pico plugged in (H20) | ⚠️ Pi ✅, Pico ❌ | ✅ Pi back on `mieweb-corp`, deploy skipped at boot, Pico registered on its own; loopback 9/9 and a 4 KB burst exact afterwards |
| R6 | Kill switch off (H21) | ✅ | ✅ "Auto-flash disabled, skipping /dev/sda1" |
| R7 | Re-flash in BOOTSEL with auto-flash on | ✅ but the deploy failed three times first (finding 8) | ✅ flashed in 13 s, "Cleared 1 deploy record(s)", copied on the **first** attempt, hard reset, skip, registered; loopback 9/9, `doctor` all good |
| R8 | Loopback L1–L9 | 5 of 9 | ✅ 9 of 9 |
| R9 | ASCII bursts 64 / 256 / 512 / 1024 / 4096 bytes (L10) | cut at 289 | ✅ all exact |
| R10 | Node-RED drives the port (see below) | not tested | ✅ opened the pty at 19200 8N1 and every send came back byte-exact; nothing came back with the wire pulled |

### Node-RED on the port

The office drives these ports from Node-RED, so the last check used it
instead of a script. Node-RED 4.1.18 with `node-red-node-serialport` was
installed on the bench Pi, running as the same user as PtyServer (this is
`main`'s install layout; PR #33 moves PtyServer to its own service user, so
group access has to be checked again there). A flow sends three payloads
through a `serial out` node on `/home/project/<serial>` and shows what a
`serial in` node gets back, as text and hex.

| Step | Sent | Received |
| --- | --- | --- |
| Wire on | `#1,1,MOVE,50\r` (13 bytes) | the same 13 bytes, about 1 s later |
| Wire on | `hello blinds\r\n` (14 bytes) | the same 14 bytes |
| Wire on | bytes 0x80–0xFF (128 bytes) | the same 128 bytes, hex `80 81 82 … ff` |
| Wire on, 11 presses 8 s apart | `#1,1,MOVE,50\r` | ✅ 11 of 11 |
| Wire pulled off one pin, 3 presses | `#1,1,MOVE,50\r` | nothing, as expected |
| Wire back on, 3 presses | `#1,1,MOVE,50\r` | ✅ 3 of 3 |

Node-RED is not part of this repository; it was installed only for the
test.

A deploy to a board that is already running, with its watchdog armed (for
example after `config.json` changes while the board is connected), still
fails once: the watchdog resets the board during the copy. The reset gives a
fresh boot, the retry lands in the boot grace period and succeeds. This was
seen each time a changed `main.py` was pushed to the running bench board.

## Next steps

- Repeat this report for PRs #33 → #36 in order, on the same rig. PR #34
  rotates the device key on every deploy, which changes `config.json` each
  time, so the skip check from finding 3 has to exclude the key (or keep it)
  there, or every re-enumeration will redeploy again.
- PRs #34–#36 also contain their own `main.py` and PtyServer changes; findings
  9–11 have to be carried into them when the stack is rebased.
- Two boards at once, and the old board A (which froze repeatedly before the
  fixes), were not retested.
