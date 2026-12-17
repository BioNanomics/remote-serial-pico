# Proposal: MechoNet blinds as a Homebridge plugin, with visitor QR control

Status: proposal, for review.

## Summary and the ask

I propose to build **homebridge-mechonet**, a Homebridge plugin written in
TypeScript. One plugin does three jobs: it is the MechoNet driver, it puts
every office blind in Apple Home, and it serves a small web page per room so
visitors on the guest WiFi can scan a QR code and move that room's blinds.

I am asking for two things: approval of this direction, and a check by IT that
a phone on the guest WiFi may reach one port on the blinds Pi.

## Where we are today

The transport layer is finished and released as v2.0.0. A Pi talks to each
Pico W over TLS with per-device authentication and over-the-air updates, and
each Pico appears on the Pi as a serial port.

On top of it, an interim Python bridge (this PR, #49) runs all 20 office blinds
from the Home app. It was tested blind by blind on 2026-12-17, and the old
Node-RED setup is switched off. That bridge works, but it is our own one-off
code, not something others can extend.

What the bench taught us, which any driver must respect:

- Blinds obey only the "A" command form (`#255.NN.255.A=UP`); after an A
  command they ignore B.
- The controller card sends no replies, so position is tracked by the
  software, not read back.
- Each blind has five positions: down, 25%, 50%, 75%, up.

## Proposal: one plugin

The plugin runs inside Homebridge on the blinds Pi. Staff and visitors both go
through it, and only its driver writes to the serial port, so commands never
collide.

```mermaid
flowchart LR
  staff["Staff iPhones<br/>Home app, Siri, automations"] -- HomeKit --> hap
  visitor["Visitor phones<br/>QR code, guest WiFi, browser"] -- HTTPS --> web
  subgraph hb["Homebridge on the blinds Pi"]
    subgraph plugin["homebridge-mechonet"]
      hap["HomeKit accessories"] --> driver
      web["Visitor web pages per room"] --> driver
      driver["MechoNet driver<br/>one queue, paced commands, positions"]
    end
  end
  driver -- "A=UP" --> pty["Serial port (v2.0.0)<br/>PtyServer, TLS to Pico W"]
  pty --> card["MechoNet card<br/>20 office blinds"]
```

- **Driver:** the logic already proven on the bench (A-only commands, a pause
  between commands, saved positions), ported to TypeScript with its tests.
- **Apple Home:** one window-covering accessory per blind, through
  Homebridge's own HomeKit layer, which handles pairing and encryption.
- **Setup:** blinds and rooms are edited in the Homebridge web UI, not in a
  file on the Pi. The plugin is published to npm, so other sites can install
  it.

## Visitor QR control

Each room gets a printed QR code. A visitor joins the guest WiFi, scans it, and
a browser page shows only that room's blinds with five position buttons. No app
or sign-in is needed, and it works on Android as well as iPhone.

The QR link carries a key that belongs to one room, so a visitor cannot reach
any other room. Safeguards:

- Only one port on the Pi is opened to the guest network, and only for these
  pages.
- Each room key can be changed at any time; old printed codes then stop
  working.
- Requests are rate-limited, and the page is served over HTTPS.
- The security design is reviewed before any visitor page goes live.

## Why Homebridge over Home Assistant

Homebridge fits our language, our users and the visitor need; Home Assistant
wins only if we later want Alexa or Google.

| | Homebridge plugin | Home Assistant integration | Current bridge (PR #49) |
| --- | --- | --- | --- |
| Language | TypeScript / JavaScript | Python only | Python |
| Matches the Pi side of this repo | Yes (PtyServer is Node) | No | No |
| Apple Home | Built in | Through its HomeKit bridge | Built in |
| Alexa, Google | Extra plugins | Built in | No |
| Visitor pages, limited to one room | Plugin serves its own pages | No per-room permissions | No |
| Others can install and extend it | npm package | HA integration | No |

## Plan

The office keeps the working PR #49 bridge until the plugin replaces it, so
nothing goes dark in between.

1. IT confirms whether guest WiFi can reach one port on the blinds Pi.
2. Bench trial: install Homebridge on the bench Pi and a first plugin driving
   2 to 3 blinds.
3. Full plugin: all 20 blinds, rooms, tests, docs, npm release.
4. Visitor pages, after a security review.
5. Switch the office over and retire the PR #49 bridge.

## Decisions needed

- [ ] Homebridge as the platform (rather than Home Assistant).
- [ ] Guest WiFi access to one port on the blinds Pi (IT).
- [ ] Visitor codes: printed and changed by hand, or rotating automatically.
- [ ] Which rooms get a QR code first (the conference rooms are the obvious
      start).
- [ ] Where the plugin lives: its own repo, or inside remote-serial-pico.
- [ ] PR #49: merge it as the interim bridge, or keep it unmerged until the
      plugin is ready.
