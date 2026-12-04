# Rolling out remote-serial-pico

Part of issue #19, "Rollout". New hardware, so this is a build-out rather than a
migration: new Pis, new boards. The installation already running elsewhere is
a separate effort and is not touched by anything here (for keeping it running,
see [When the WiFi password changes](wifi-password-change.md), "installs older
than #33").

The order matters because of one fact: **every protocol change after a board
is installed is a physical visit to that board**, unless it can be delivered
over the air (Phase F), and over-the-air updates cannot change the protocol
they themselves travel on.

## 1. Freeze the protocol

When: after Phase G (encryption) is merged, because G changes what goes on the
wire. Before the first board is installed anywhere.

- Mark `docs/protocol.md` as frozen for version 1, with the date and the commit.
- From then on, existing opcodes and payloads do not change. New features use
  the reserved opcode ranges and must be ignorable by boards that do not know
  them (already how the firmware treats unknown opcodes).
- Anything that cannot be added that way is a new protocol version, which means
  re-provisioning every board over USB. Avoid.

## 2. One release build

- Bump `FIRMWARE_VERSION` on `main` (per the #35 review: on `main` after the
  merges, not in a pull request) and tag the release.
- Record the release's firmware hash (`remote-serial-pico status` and the
  server log print it). Every board in the field should report exactly this
  hash; a different one is refused (`FirmwareMismatch: refuse`).
- All firmware phases (B–G) ship in this one image, so each board needs a
  single USB provisioning (#19: "batch the firmware-side phases into as few
  reflashes as possible").

## 3. Bench run on the release build

Before any board is mounted, the release passes the full bench run on a bench
Pi and bench board, as done for the earlier phases
([bench report](bench-test-2026-11.md); results in the #33–#36 descriptions):

- [ ] `install` on a freshly imaged Pi; `doctor` all green; second `install`
      changes nothing; reboot brings everything back.
- [ ] A blank board held in BOOTSEL is auto-flashed, deployed, provisioned with
      its key and authenticated, with no manual step.
- [ ] Every byte value relays both ways through a GP4–GP5 loopback; Node-RED
      works through the port.
- [ ] Control channel: `status`, `identify`, `uart set` (with and without
      `--save`), `reboot`, `listen`.
- [ ] Over the air: an update, a deliberately broken image rolled back by
      `boot.py`, two boards updated strictly one after the other.
- [ ] Encryption: a packet capture shows no serial command in clear text.
- [ ] A wrong or missing device key is refused; a board on other firmware is
      refused.

## 4. One production canary

- One Pi and one board in a real location, on the release build, with
  `FirmwareUpdate: false`.
- Watch it for an agreed period (suggested: a week of normal use). Each day:
  `remote-serial-pico status` (connected, expected hash), the server log (no
  refusals, no repeated reconnects), `ctl <board> status` (uptime keeps
  growing; "connections since boot" and "serial read errors" stay low).
- Go on only if it ran the whole period without a visit.

## 5. The rest

- Provision each remaining board over USB on its Pi (one plug-in each), mount
  it, check it in `status`.
- Keep `FirmwareUpdate: false`. For a later firmware change: release build →
  bench run → `ctl <board> update` on the canary → watch → then
  `FirmwareUpdate: true`. The server updates one board at a time and starts
  the next only when the previous one is back on the new firmware; a board
  whose new image does not register is rolled back by `boot.py`.

## If something goes wrong

- A bad image that crashes or never registers rolls itself back (Phase F); the
  server logs it, and a board that never comes back keeps the remaining
  updates paused.
- A board can always be re-provisioned over USB on its Pi.
- The Pi: reinstall the previous release (`sudo npm i -g` the previous package,
  `sudo remote-serial-pico install`); `config.yaml`, the serial map and the
  key store are kept.
- The WiFi password changes: [When the WiFi password changes](wifi-password-change.md).

## Checklist (mirrors #19)

- [ ] Protocol frozen (after Phase G)
- [ ] Release build tagged, firmware hash recorded
- [ ] Bench run on the release build passed
- [ ] Canary installed and watched
- [ ] Remaining boards provisioned and mounted
