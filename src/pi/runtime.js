'use strict';
// The parts of PtyServer that can be tested without node-pty, a socket or a
// Pi: where the config file is, which address to listen on, and the small
// state file `remote-serial-pico status` reads. Node built-ins only, so the
// installer can use the same address logic before `npm install` has run.

const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync } = require('child_process');

const CONFIG_ENV = 'REMOTE_SERIAL_PICO_CONFIG';

// --config <file> on the command line (what the systemd unit passes), else the
// environment variable, else config.yaml next to PtyServer.js for running from
// a checkout during development.
function configPathFrom(argv, env = process.env, fallbackDir = __dirname) {
    const i = argv.indexOf('--config');
    if (i !== -1 && argv[i + 1]) return argv[i + 1];
    const eq = argv.find(a => a.startsWith('--config='));
    if (eq) return eq.slice('--config='.length);
    if (env[CONFIG_ENV]) return env[CONFIG_ENV];
    return path.join(fallbackDir, 'config.yaml');
}

function isIPv4(text) {
    const parts = String(text).split('.');
    return parts.length === 4 && parts.every(p => /^\d{1,3}$/.test(p) && Number(p) <= 255);
}

function ipv4Of(iface, interfaces) {
    const entry = (interfaces[iface] || []).find(a => (a.family === 'IPv4' || a.family === 4) && !a.internal);
    return entry ? { address: entry.address, cidr: entry.cidr || null } : null;
}

// BindAddress from config.yaml -> what to pass to server.listen().
//   missing or 0.0.0.0   every interface (doctor reports this as a problem)
//   an IPv4 address      that address
//   an interface name    that interface's IPv4 address now, or null if it has
//                        none yet (the caller waits and tries again)
function resolveBindAddress(bind, interfaces = os.networkInterfaces()) {
    const value = String(bind === undefined || bind === null ? '' : bind).trim();
    if (!value || value === '0.0.0.0') return { address: '0.0.0.0', all: true, source: 'all interfaces' };
    if (isIPv4(value)) return { address: value, all: false, source: 'configured address' };
    const found = ipv4Of(value, interfaces);
    if (!found) return null;
    return { address: found.address, cidr: found.cidr, all: false, source: `interface ${value}` };
}

// "10.42.0.1/24" -> "10.42.0.0/24": the subnet a firewall rule should allow.
function networkOf(cidr) {
    const m = /^(\d+\.\d+\.\d+\.\d+)\/(\d+)$/.exec(String(cidr || ''));
    if (!m || !isIPv4(m[1]) || Number(m[2]) > 32) return null;
    const bits = Number(m[2]);
    const ip = m[1].split('.').reduce((n, p) => (n * 256) + Number(p), 0);
    const mask = bits === 0 ? 0 : (0xFFFFFFFF << (32 - bits)) >>> 0;
    const net = (ip & mask) >>> 0;
    return `${[net >>> 24, (net >>> 16) & 255, (net >>> 8) & 255, net & 255].join('.')}/${bits}`;
}

// The interface the Picos reach this Pi on, for a fresh config.yaml. Same
// preference as the deployer: the WiFi interface if it has an address (a Pi
// hosting the Picos' access point has no default route there), otherwise
// whichever interface carries the default route.
function detectBindInterface(interfaces = os.networkInterfaces(), defaultRouteDev = null, wifi = 'wlan0') {
    if (ipv4Of(wifi, interfaces)) return wifi;
    if (defaultRouteDev && ipv4Of(defaultRouteDev, interfaces)) return defaultRouteDev;
    return null;
}

// What PtyServer knows about each board, for `remote-serial-pico status`.
// Board-supplied strings are cut down to printable ASCII before they are
// stored, so nothing a board sends can forge a line of status output.
function clean(text, max = 64) {
    return String(text === undefined || text === null ? '' : text).replace(/[^\x20-\x7e]/g, '?').slice(0, max);
}

class StateFile {
    constructor(file, fsx = fs, now = () => new Date()) {
        this.file = file;
        this.fsx = fsx;
        this.now = now;
        this.picos = {};
        this.expectedHash = null;   // hash of the firmware this Pi deploys
        this.onError = () => {};
    }

    connected(name, { serial, fw, hash, protocol, peer }) {
        this.picos[name] = {
            serial: clean(serial), firmware: clean(fw), hash: clean(hash), protocol: clean(protocol, 8),
            peer: clean(peer), connected: true, since: this.now().toISOString()
        };
        this.save();
    }

    disconnected(name) {
        if (!this.picos[name] || !this.picos[name].connected) return;
        this.picos[name].connected = false;
        this.picos[name].since = this.now().toISOString();
        this.save();
    }

    allDisconnected() {
        for (const name of Object.keys(this.picos)) this.picos[name].connected = false;
        this.save();
    }

    // Write-then-rename, so a reader never sees half a file.
    save() {
        if (!this.file) return;
        const body = JSON.stringify({ updatedAt: this.now().toISOString(), pid: process.pid, expectedHash: this.expectedHash, picos: this.picos }, null, 2) + '\n';
        const tmp = `${this.file}.tmp`;
        try {
            this.fsx.writeFileSync(tmp, body, { mode: 0o644 });
            this.fsx.renameSync(tmp, this.file);
        } catch (err) {
            this.onError(err);
        }
    }
}

function readState(file, fsx = fs) {
    try {
        const parsed = JSON.parse(fsx.readFileSync(file, 'utf8'));
        return parsed && typeof parsed.picos === 'object' && parsed.picos ? parsed : null;
    } catch {
        return null;
    }
}

// The hash a board running exactly the firmware in `picoDir` reports in
// REGISTER: firmware.json, then every file it lists, each as name, 0x00,
// contents, 0x00. Must match firmware_hash() in src/pico/net_util.py.
function firmwareHash(picoDir, fsx = fs, length = 16) {
    try {
        const manifest = 'firmware.json';
        const names = [manifest, ...JSON.parse(fsx.readFileSync(path.join(picoDir, manifest), 'utf8')).files];
        const h = crypto.createHash('sha256');
        for (const name of names) {
            h.update(name).update(Buffer.from([0])).update(fsx.readFileSync(path.join(picoDir, name))).update(Buffer.from([0]));
        }
        return h.digest('hex').slice(0, length);
    } catch {
        return null;
    }
}

function firmwareFiles(picoDir, fsx = fs) {
    return ['firmware.json', ...JSON.parse(fsx.readFileSync(path.join(picoDir, 'firmware.json'), 'utf8')).files];
}

// Everything a board needs to become the firmware in `picoDir`: each file's
// bytes and SHA-256, plus the hash the board will report afterwards. This is
// what a firmware update sends (Phase F). boot.py is not in it: the manifest
// lists it under "usb_only", because the recovery path is never replaced over
// the air. Null if the firmware on disk is incomplete.
function firmwareBundle(picoDir, fsx = fs) {
    try {
        const files = firmwareFiles(picoDir, fsx).map((name) => {
            const data = fsx.readFileSync(path.join(picoDir, name));
            return { name, data, sha256: crypto.createHash('sha256').update(data).digest('hex') };
        });
        const hash = firmwareHash(picoDir, fsx);
        return hash ? { hash, files } : null;
    } catch {
        return null;
    }
}

// The key store: one `<16 hex serial id>: <64 hex key>` per line, written by
// the deployer. Parsed by hand, not as YAML: an all-digit serial id would
// come back from a YAML parser as a number. Lines that are not exactly a
// serial id and a 256-bit key are ignored.
function parseSecrets(text) {
    const out = new Map();
    for (const raw of String(text).split('\n')) {
        const m = /^\s*['"]?([0-9a-fA-F]{16})['"]?\s*:\s*['"]?([0-9a-fA-F]{64})['"]?\s*$/.exec(raw);
        if (m) out.set(m[1].toLowerCase(), Buffer.from(m[2], 'hex'));
    }
    return out;
}

// Reads the key store again only when it has changed, so a board that was
// just provisioned (or re-keyed) is recognised without restarting the server.
class SecretStore {
    constructor(file, fsx = fs) {
        this.file = file;
        this.fsx = fsx;
        this.mtime = -1;
        this.keys = new Map();
        this.onError = () => {};
    }

    get(serialId) {
        try {
            const st = this.fsx.statSync(this.file);
            if (st.mtimeMs !== this.mtime) {
                this.keys = parseSecrets(this.fsx.readFileSync(this.file, 'utf8'));
                this.mtime = st.mtimeMs;
            }
        } catch (err) {
            this.keys = new Map();
            this.mtime = -1;
            this.onError(err);
        }
        return this.keys.get(String(serialId).toLowerCase()) || null;
    }
}

// A pty slave is created 0620 owner:tty, so only the service user could open
// the port. Give it to the service's own group, read-write, so members of
// that group (the person who ran the installer, Node-RED running as them) can
// open it and nobody else can.
function sharePtyWithGroup(ptsName, fsx = fs, ids = { uid: process.getuid(), gid: process.getgid() }) {
    fsx.chownSync(ptsName, ids.uid, ids.gid);
    fsx.chmodSync(ptsName, 0o660);
}

// A new pty starts in the terminal's line-editing ("cooked") mode: ICANON,
// ECHO, ICRNL, ONLCR and friends. A program that opens the port without
// switching it to raw mode itself then (seen on the bench, issue #39):
//   - gets nothing until a newline arrives, so a one-byte answer such as an
//     ACK is never delivered and the protocol waits forever;
//   - has every byte from the device echoed straight back to the device;
//   - sees bytes changed: control characters echoed as ^X, CR and LF
//     translated.
// A serial line is expected to pass bytes as they are, so every port starts in
// raw mode. A program can still change it.
const STTY = '/bin/stty';
function makePtyRaw(ptsName, run = (cmd, args) => execFileSync(cmd, args, { stdio: ['ignore', 'ignore', 'pipe'], timeout: 5000 })) {
    run(STTY, ['-F', ptsName, 'raw', '-echo']);
}

// Which board may be sent a firmware update over the air, and when (issue #19
// Phase F). One board at a time, and the next one only once the previous one
// has come back from its update: on the new firmware (done), or on its old one
// (boot.py rolled it back, logged as an error). A board that never comes back
// keeps the others waiting, which is the safe way for a bad image to fail
// (review of #36). Each board is offered an update at most maxAttempts times
// per server run, so one that keeps reporting the old hash cannot loop.
class UpdateGate {
    constructor({ enabled = false, maxAttempts = 2, log = () => {} } = {}) {
        this.enabled = enabled;          // FirmwareUpdate: true
        this.maxAttempts = maxAttempts;
        this.log = log;
        this.inProgress = null;          // serial id sent an update and not yet back
        this.attempts = new Map();       // serial id -> times offered this run
        this.once = new Set();           // serial ids an operator allowed (ctl update)
        this.installed = new Map();      // serial id -> hash it ran before an accepted update
        this.offeredFrom = new Map();    // serial id -> hash it ran when it was sent the update
    }

    // `ctl <name> update`: let this board be updated once, whatever `enabled` says.
    allow(serialId) {
        this.once.add(serialId);
        this.attempts.delete(serialId);
    }

    // `serialId` has authenticated and runs `info.hash`; `current` is the hash
    // of the firmware this Pi deploys. Call this before anything else for every
    // authenticated board. Returns the hash it ran before an update that has
    // now completed, or null.
    back(serialId, info, current) {
        let completedFrom = null;
        if (this.installed.has(serialId)) {
            const from = this.installed.get(serialId);
            if (info.hash === current) completedFrom = from;
            else this.log('error', `firmware update: ${serialId} came back on hash ${info.hash}, not the new firmware (${current}); boot.py most likely rolled it back`);
        } else if (this.inProgress === serialId && this.offeredFrom.has(serialId) && info.hash === current) {
            // Its "installed, restarting" reply never arrived (seen on the bench
            // when the Pi's WiFi renewed its address mid-update), but it is back
            // on the new firmware: the update completed.
            completedFrom = this.offeredFrom.get(serialId);
        }
        this.installed.delete(serialId);
        this.offeredFrom.delete(serialId);
        if (this.inProgress === serialId) this.inProgress = null;
        if (info.hash === current) this.attempts.delete(serialId);
        return completedFrom;
    }

    // An authenticated board runs other firmware: may it be sent the update now?
    offer(serialId, info) {
        if (!this.enabled && !this.once.has(serialId)) return false;
        if (this.inProgress) {
            const why = this.installed.has(this.inProgress) ? 'has not come back from its update yet' : 'is being updated';
            this.log('info', `firmware update: ${serialId} needs one, but ${this.inProgress} ${why}; one board at a time`);
            return false;
        }
        const attempts = this.attempts.get(serialId) || 0;
        if (attempts >= this.maxAttempts) {
            this.log('error', `firmware update: ${serialId} was sent the update ${attempts} times and still reports hash ${info.hash}; not trying again until the server restarts`);
            return false;
        }
        this.attempts.set(serialId, attempts + 1);
        this.once.delete(serialId);
        this.inProgress = serialId;
        this.offeredFrom.set(serialId, info.hash);
        return true;
    }

    // The offer could not be made after all (no firmware to send): undo it.
    cancel(serialId) {
        if (this.inProgress !== serialId) return;
        this.inProgress = null;
        this.offeredFrom.delete(serialId);
        this.attempts.set(serialId, Math.max(0, (this.attempts.get(serialId) || 1) - 1));
    }

    // The board answered the update. A rejected or failed update frees the slot
    // at once; an installed one keeps it until the board is back (see back()).
    finished(serialId, ok, detail) {
        if (!ok) {
            if (this.inProgress === serialId) this.inProgress = null;
            this.offeredFrom.delete(serialId);
            return;
        }
        this.installed.set(serialId, detail.from);
        this.log('info', `firmware update: ${serialId} is restarting on the new firmware; other boards wait until it is back`);
    }
}

// A Pico connection must authenticate and register within timeoutMs, or it
// is closed. A firmware update runs between the two (Phase F), and a large one
// on a slow network takes longer than that: the 10 s limit cut off a 104 KB
// update after 10 of its 13 s on the bench (2026-12-09, found testing #41).
// So while an update is in flight the deadline moves on; the update has its
// own limit (session.js, UPDATE_TIMEOUT_MS). Returns a function that cancels.
function guardHandshake({ timeoutMs, isDone, isUpdating, onExpired, setTimer = setTimeout, clearTimer = clearTimeout }) {
    let timer = null;
    const check = () => {
        timer = null;
        if (isDone()) return;              // registered, or already closed
        if (isUpdating()) { timer = setTimer(check, timeoutMs); return; }
        onExpired();
    };
    timer = setTimer(check, timeoutMs);
    return () => { if (timer) clearTimer(timer); timer = null; };
}

// --- the Pi's TLS certificate (Phase G) ----------------------------------------
//
// A self-signed P-256 certificate, built here rather than by `openssl req`:
// the validity window a clockless board needs (2000-2099) takes `-not_before`,
// which OpenSSL only has from 3.4, and Pi OS images before trixie ship 3.0.
// Node makes the key and the ECDSA signature; this only encodes the X.509
// structure around them (RFC 5280), and every TLS stack the project uses
// parses it in the tests: Node, OpenSSL (CPython, the simulator) and mbedTLS
// (MicroPython). Boards pin the exact certificate, so it is its own CA.

function der(tag, ...parts) {
    const body = Buffer.concat(parts.map((p) => (Buffer.isBuffer(p) ? p : Buffer.from(p))));
    let len;
    if (body.length < 0x80) len = Buffer.from([body.length]);
    else {
        const bytes = [];
        for (let n = body.length; n > 0; n >>= 8) bytes.unshift(n & 0xff);
        len = Buffer.from([0x80 | bytes.length, ...bytes]);
    }
    return Buffer.concat([Buffer.from([tag]), len, body]);
}
const derSeq = (...p) => der(0x30, ...p);
function derOid(oid) {
    const [a, b, ...rest] = oid.split('.').map(Number);
    const out = [40 * a + b];
    for (const n of rest) {
        const chunk = [n & 0x7f];
        for (let v = n >>> 7; v > 0; v >>>= 7) chunk.unshift(0x80 | (v & 0x7f));
        out.push(...chunk);
    }
    return der(0x06, Buffer.from(out));
}
function derTime(date) {
    const p = (n, w = 2) => String(n).padStart(w, '0');
    const y = date.getUTCFullYear();
    const rest = `${p(date.getUTCMonth() + 1)}${p(date.getUTCDate())}${p(date.getUTCHours())}${p(date.getUTCMinutes())}${p(date.getUTCSeconds())}Z`;
    // RFC 5280: UTCTime through 2049, GeneralizedTime from 2050.
    return y < 2050 ? der(0x17, `${p(y % 100)}${rest}`) : der(0x18, `${p(y, 4)}${rest}`);
}

function makeTlsCertificate({ name = 'remote-serial-pico', notBefore = new Date(Date.UTC(2000, 0, 1)),
                              notAfter = new Date(Date.UTC(2099, 11, 31, 23, 59, 59)) } = {}) {
    const { privateKey, publicKey } = crypto.generateKeyPairSync('ec', { namedCurve: 'P-256' });
    const ecdsaSha256 = derSeq(derOid('1.2.840.10045.4.3.2'));
    const dn = derSeq(der(0x31, derSeq(derOid('2.5.4.3'), der(0x0c, name))));
    const serial = crypto.randomBytes(16);
    serial[0] = 0x40 | (serial[0] & 0x3f);               // positive, with no leading zero byte (minimal DER)
    const spki = publicKey.export({ type: 'spki', format: 'der' });
    const ski = crypto.createHash('sha1').update(spki).digest();
    const ext = (oid, critical, value) => derSeq(derOid(oid), ...(critical ? [der(0x01, Buffer.from([0xff]))] : []), der(0x04, value));
    const extensions = der(0xa3, derSeq(
        ext('2.5.29.19', true, derSeq(der(0x01, Buffer.from([0xff])))),       // basicConstraints: CA
        ext('2.5.29.14', false, der(0x04, ski)),                              // subjectKeyIdentifier
        ext('2.5.29.35', false, derSeq(der(0x80, ski))),                      // authorityKeyIdentifier (itself)
        ext('2.5.29.17', false, derSeq(der(0x82, name)))                      // subjectAltName: DNS name
    ));
    const tbs = derSeq(
        der(0xa0, der(0x02, Buffer.from([2]))),          // version 3
        der(0x02, serial),
        ecdsaSha256,
        dn,
        derSeq(derTime(notBefore), derTime(notAfter)),
        dn,
        spki,
        extensions
    );
    const signature = crypto.sign('sha256', tbs, { key: privateKey, dsaEncoding: 'der' });
    const certDer = derSeq(tbs, ecdsaSha256, der(0x03, Buffer.from([0]), signature));
    const pem = (label, buf) => `-----BEGIN ${label}-----\n${buf.toString('base64').match(/.{1,64}/g).join('\n')}\n-----END ${label}-----\n`;
    return { certPem: pem('CERTIFICATE', certDer), keyPem: privateKey.export({ type: 'pkcs8', format: 'pem' }) };
}

// Lets something be said about each key (a peer's address) at most once per
// interval, counting what it held back. take() returns null to stay quiet, or
// how many were held back since the key was last reported. Keys not seen for
// two intervals are forgotten, so the map stays as small as the set of peers
// that are failing right now.
class PerKeyThrottle {
    constructor({ intervalMs = 5 * 60 * 1000, now = Date.now } = {}) {
        this.intervalMs = intervalMs;
        this.now = now;
        this.seen = new Map();
    }

    take(key) {
        const t = this.now();
        for (const [k, e] of this.seen) if (t - e.at >= 2 * this.intervalMs) this.seen.delete(k);
        const e = this.seen.get(key);
        if (e && t - e.at < this.intervalMs) { e.held++; return null; }
        this.seen.set(key, { at: t, held: 0 });
        return e ? e.held : 0;
    }
}

// The address of a peer whose TLS handshake failed. By the time a server's
// tlsClientError fires the peer has usually gone and the TLS socket no longer
// knows its address, so record it from the raw TCP socket as it arrives (the
// TLS socket's _parent) and fall back to remoteAddress.
function trackPeerAddresses(server) {
    const seen = new WeakMap();
    server.on('connection', (raw) => seen.set(raw, raw.remoteAddress));
    return (socket) => (socket && ((socket._parent && seen.get(socket._parent)) || socket.remoteAddress)) || 'an unknown address';
}

module.exports = {
    CONFIG_ENV, configPathFrom, isIPv4, ipv4Of, resolveBindAddress, networkOf, detectBindInterface,
    StateFile, readState, clean, sharePtyWithGroup, makePtyRaw, firmwareHash, firmwareFiles, firmwareBundle,
    parseSecrets, SecretStore, UpdateGate, guardHandshake, makeTlsCertificate, PerKeyThrottle,
    trackPeerAddresses
};
