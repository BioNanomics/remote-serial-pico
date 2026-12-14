# Phase G: encrypting the link between the Pi and the Picos

Part of issue #19. Status: **decided: TLS (option A), implemented** on this
branch. The specification is the "Transport: TLS" section of
[protocol.md](./protocol.md); this file keeps the reasoning and the
measurements behind it.

## Why

Since Phase D every frame between the Pi and a Pico is **authenticated**: a
board must prove it holds its per-device key, the Pi proves the same back, and
every later frame carries a 16-byte HMAC tag over a 64-bit counter, so frames
cannot be forged, altered or replayed. They are not **secret**: anyone who can
capture the WiFi traffic of a client with the network's password reads every
serial command and response in clear text.

Acceptance criteria from #19 that this phase has to meet:

- Traffic capture reveals no serial commands or responses.
- A replayed capture of a valid session is rejected (already true since D).
- Secrets are unique per device and never logged (already true since D).

Not a goal: protecting a board someone can plug into USB (its key is in
`config.json` in clear text; accepted in D).

## The two options in #19

### A. TLS (MicroPython `tls`/`ssl`, mbedTLS)

The Pi serves the existing protocol inside TLS 1.2 with its own certificate;
each Pico checks that certificate against a fingerprint written into its
`config.json` over USB at provisioning, next to its device key. The device-key
handshake from Phase D then runs inside TLS, unchanged.

- For: standard, reviewed cryptography; nothing to design.
- Against: memory. The RP2040 has 264 KB of RAM and the running firmware leaves
  about 35–50 KB free (`ctl status`, Dec 2026). An mbedTLS client needs buffers
  for records plus the handshake; whether that fits next to the relay, the
  control channel and the update receiver is the open question. Every
  reconnect pays a full handshake (likely seconds on an RP2040; to be measured).
- Also: certificate lifetime and replacement on the Pi; the Pico's clock is not
  set, so expiry cannot be checked on the board (pinning the exact certificate
  avoids needing it).

### B. AES-CTR + the existing HMAC tags (encrypt-then-MAC)

Phase D already derives a fresh key per direction for every connection from
the device key and both nonces (`docs/protocol.md`, "Authentication"). Derive
an encryption key per direction the same way (a new label, e.g. `"rsp1 enc
pico->pi"`), encrypt every frame payload after the handshake with AES-128-CTR
using the frame counter as the nonce (unique per key, never reused because the
keys change every connection), and compute the existing tag over the
**ciphertext**.

- For: small and predictable: one AES pass per frame, no extra round trips, no
  certificates; reuses the key schedule, counters and tests that already exist.
- Against: our own construction. Has to be specified precisely (key labels,
  nonce layout, what is encrypted)
  and reviewed; needs `cryptolib` AES on the Pico W build. Only the payload
  is encrypted; the frame header (magic, version, opcode, SEQ, LEN) and the
  CRC stay readable, so frames can still be delimited and the opcode is still
  covered by the tag.

Opcodes `0x50`–`0x5F` are reserved for negotiating either option.

## Measure first (bench, before choosing)

1. Does MicroPython 1.29 on the Pico W provide `tls` (TLS client with
   `SSLContext`, `load_verify_locations`/pinning) and `cryptolib` with AES
   (and is CTR mode compiled in)?
2. TLS: free memory before and after a handshake to a test TLS server on the
   bench Pi (separate port; the real service untouched), with `main.py`'s
   modules loaded; handshake time; sustained relay throughput.
3. AES-CTR: cost per frame on the Pico (a 1 KB burst through the loopback, as in
   the #35 bench test) and free memory.

The numbers and a recommendation go to #19 for a decision.

## Measured (2026-12-04)

Bench Pico W, MicroPython 1.29.0 (Mbed TLS 3.6.6), the board's own firmware
modules loaded, office WiFi, a test TLS server on the bench Pi (Node.js,
self-signed P-256 certificate). A script run with `mpremote run`; no file on
the board was changed.

| What | Result |
| --- | --- |
| Free heap, fresh interpreter | 183,568 bytes |
| Free heap, firmware modules imported (`net_util`, `frame`, `auth`, `control`, `update`) | 164,192 bytes |
| `cryptolib` AES-128 **CTR** | **not available** (`ValueError('mode')`): not compiled into this build |
| `cryptolib` AES-128 CBC / ECB | available, about 1.5 ms per 1 KB |
| TLS client (`ssl.SSLContext`, `CERT_REQUIRED`, `load_verify_locations(cadata=…)`) | available |
| TLS handshake | **1.47 s**; TLS 1.2, `ECDHE-ECDSA-AES128-GCM-SHA256` |
| Heap held by one open TLS session | **about 23 KB** (158,352 → 135,136 free) |
| 20 × 1 KB written and echoed back over TLS | identical; 9.5 s, dominated by WiFi round trips (~0.3 s each, see #39), not by TLS |
| Heap after closing the session | back to within 3 KB of before |
| Certificate check with the board's clock at its default (2021) | **refused**: "The certificate validity starts in the future" |

What it means:

- **Option B as specified does not exist on this firmware**: CTR mode would
  have to be built in Python from ECB (a Python XOR per byte per frame) or the
  design changed to CBC with padding. Either way it is more of our own crypto.
- **Option A fits, with plenty of room.** One open session holds about 23 KB
  and a handshake needs about 35–45 KB at its peak, against about 141 KB free
  with the whole firmware loaded (measured below). An earlier note here read
  `ctl status`'s free-memory figure as the headroom; that figure is
  `gc.mem_free()` without a collection first, so it includes uncollected
  garbage and swings by tens of KB from one reading to the next.
- **The board has no clock**, so a certificate checked against dates is refused
  after every start. Fix without a clock: issue the Pi's certificate with a
  validity window that starts long before the board's default date (for
  example 2000-01-01 to 2099-12-31), and pin that exact certificate on each
  board (written into `config.json` over USB at provisioning, next to the
  device key), so dates do not matter for security.
- 1.5 s per handshake is paid on each (re)connect, not per frame.

### The real firmware over TLS (2026-12-04)

The board's own `main.py`, unchanged except that the TCP socket is wrapped in
TLS right after `connect()` (run with `mpremote run`, nothing written to the
board), talking to a TLS proxy on the bench Pi in front of the real PtyServer:

| What | Result |
| --- | --- |
| Handshake inside the running firmware | 1,753 ms; free heap (after a collection) **141,264 → 117,968** bytes |
| Phase D handshake inside TLS | registered and authenticated as usual (the Pi proved it holds the key) |
| Heartbeat and relay | PING/PONG; the loopback relayed all 256 byte values and a 1 KB burst |
| Packet capture on the Pi's WiFi (`tcpdump`, port of the TLS link) with a marker phrase sent through the serial link three times | marker found **0** times (encrypted) |
| Control: capture of the unencrypted hop inside the Pi (proxy → PtyServer) | marker found **6** times (3 sent, 3 echoed), so the capture method sees plain text when there is any |
| Certificate valid 2000-01-01 to 2099-12-31, board clock **not** set | accepted: the no-clock fix works |
| SSL socket API on the board | `send`, `recv`, `sendall`, `read`, `write`, `setblocking`, `close`; `select.poll` works; **no `settimeout`** (the timeout set on the plain socket before `connect()` still applies) |

Peak heap during a handshake, found by filling the heap with ballast before
connecting (firmware modules loaded): handshake and a 512-byte echo **succeed
with 45 KB free** and **fail with 35 KB free** (`OSError(12)`, out of memory).

**Recommendation: option A (TLS)**, keeping the Phase D handshake and frame tags
inside it (device identity and the one-board-one-key property stay exactly as
they are). Decision for #19.

## What was built

- [x] **Pi certificate.** `install` creates a P-256 key and a self-signed
      certificate once (`runtime.js` `makeTlsCertificate`, no `openssl`
      needed), valid 2000-2099 for a board without a clock, named
      `remote-serial-pico`. The key is `0600` and the service user's; the pair
      is never replaced (every board pins it); `doctor` checks it.
- [x] **Pinning.** The deployer writes the certificate into each board's
      `config.json` (`TLS_CERT`, base64 DER), over USB, next to the device key.
      No certificate on the Pi: nothing is deployed.
- [x] **Server.** `PtyServer` listens with `tls.createServer` (TLS 1.2+, the
      TLS handshake has its own 10 s, then the login another 10 s) and logs
      a failed handshake as `TLS handshake failed with <address>`, at most
      once every 5 minutes per address.
- [x] **Board.** `main.py` wraps the socket after `connect()`
      (`CERT_REQUIRED`, its pinned certificate as the only CA), collects
      garbage first, and reads the bytes TLS has already decrypted before
      waiting on `poll()` again. Without `TLS_CERT` it does not connect.
- [x] **Phase D unchanged inside it**: the REGISTER handshake, frame tags and
      firmware update run as before, so no new opcode was needed (`0x50`-`0x5F`
      stay free) and `VER` stays 1.
- [x] **Simulator tests** (`firmware.sim.test.js`, the real `main.py`): every
      existing test now over TLS; a capture of a session carrying a marker
      both ways contains neither the marker nor the board id; a server with
      another certificate gets nothing; a clear-text server gets nothing; a
      board without the certificate never connects.
- [x] **Install test** (`test/install/run.sh`): the fake board and the
      simulated boards connect over TLS; a clear-text board, even one with the
      right key, is refused and the refusal is logged; key and certificate
      modes; the certificate survives a reboot unchanged.
- [ ] Bench test on hardware: install on the bench Pi, plug a board in, packet
      capture with a marker, firmware update over TLS, an old clear-text board
      refused.

**Changeover.** Like Phase D, installing this stops serving boards that run
older firmware: each comes back after one plug-in to the Pi's USB port.
