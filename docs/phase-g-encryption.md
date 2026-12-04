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
