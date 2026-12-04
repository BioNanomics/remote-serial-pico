# Phase G: encrypting the link between the Pi and the Picos

Part of issue #19. Status: **design, to be decided** (no protocol or firmware
change yet).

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

## Plan once decided

- [ ] Specify the chosen option in `docs/protocol.md` (and the negotiation in
      `0x50`–`0x5F`), so a board that cannot encrypt is refused, not served in
      clear text.
- [ ] Pi side (`session.js`/`auth.js`) and Pico side (`net_util.py`/`auth.py`),
      with the cross-language checks in `interop.test.js` (CPython and
      MicroPython) extended to the new keys and ciphertexts.
- [ ] Firmware simulator tests: encrypted relay both ways, a tampered
      ciphertext rejected, a board without encryption refused.
- [ ] Bench test on hardware, including a packet capture showing no serial
      command in clear text, and the over-the-air update still working
      (update frames are encrypted too).
