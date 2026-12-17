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
- All firmware phases (B–G) and setup mode (#41) ship in this one image, so
  each board needs a single USB provisioning (#19: "batch the firmware-side
  phases into as few reflashes as possible").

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
- [ ] Encryption: a packet capture shows no serial command in clear text, and
      an over-the-air update still works.
- [ ] Setup mode (#41), one board per level: `high` refuses a setup request;
      `secure` asks for a new passcode, then joins the network given on the
      page and keeps it across a power cycle; `open` shows its status without
      passwords. Setup mode starts by itself when every network fails, and
      closes after 10 minutes unused.
- [ ] A wrong or missing device key is refused; a board on other firmware is
      refused.

## 4. Choose each board's security level

Before a board is plugged into its Pi for the first time, decide what it may do
when it cannot join WiFi (#41, [Setup mode](setup-portal.md)). It is set in the
Pi's `config.yaml` and delivered with the USB provisioning:

```yaml
PicoSecurity: high                       # the default for every board
PicoSecurity.<serial>: secure            # only for the boards that differ
```

- `high` for anything that acts on the world (blinds, lights, locks): it never
  offers a setup network, so nobody nearby can move it to another network.
  After a WiFi change it is fixed over USB.
- `secure` where someone changing the WiFi would be a nuisance, not a danger:
  a setup network protected by a passcode, which must be changed on first use.
- `open` only for read-only devices: an open setup network that also shows the
  board's status.

Write the chosen level next to each board's serial in the installation notes.
Changing it later is another USB provisioning.

## 5. One production canary

- One Pi and one board in a real location, on the release build, with
  `FirmwareUpdate: false`.
- Watch it for an agreed period (suggested: a week of normal use). Each day:
  `remote-serial-pico status` (connected, expected hash), the server log (no
  refusals, no repeated reconnects), `ctl <board> status` (uptime keeps
  growing; "connections since boot" and "serial read errors" stay low).
- Go on only if it ran the whole period without a visit.

## 6. The rest

- Provision each remaining board over USB on its Pi (one plug-in each), with
  its security level from step 4 already in `config.yaml`; mount it, check it
  in `status`.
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
  A `secure` or `open` board offers its setup network once every network has
  failed, and is given the new password from a phone
  ([Setup mode](setup-portal.md)); a `high` board needs its Pi and the USB
  cable.

## Checklist (mirrors #19)

- [x] Protocol frozen (after Phase G): 2026-12-15, `main` at `d25902f`
- [x] Release build tagged, firmware hash recorded: `v2.0.0` on `2715d46`, hash `37b5be0b8f327850`
- [x] Bench run on the release build passed: 2026-12-15, results on #48
- [x] Security level chosen and recorded for every board: 2026-12-15, blinds
      and lights boards both `high` (they act on the world; Doug on #41), so the
      default stands and `config.yaml` needs no `PicoSecurity` entry
- [ ] Canary installed and watched
- [ ] Remaining boards provisioned and mounted
