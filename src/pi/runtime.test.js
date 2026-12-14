const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const R = require('./runtime.js');

const IFACES = {
    lo: [{ family: 'IPv4', address: '127.0.0.1', internal: true, cidr: '127.0.0.1/8' }],
    eth0: [{ family: 'IPv6', address: 'fe80::1', internal: false }, { family: 'IPv4', address: '10.3.177.167', internal: false, cidr: '10.3.177.167/16' }],
    wlan0: [{ family: 'IPv4', address: '10.42.0.1', internal: false, cidr: '10.42.0.1/24' }],
    wlan1: [{ family: 'IPv6', address: 'fe80::2', internal: false }]
};

test('config path: --config beats the environment, which beats the file next to PtyServer', () => {
    assert.strictEqual(R.configPathFrom(['--config', '/a/config.yaml'], { [R.CONFIG_ENV]: '/b' }, '/src'), '/a/config.yaml');
    assert.strictEqual(R.configPathFrom(['--config=/c/config.yaml'], {}, '/src'), '/c/config.yaml');
    assert.strictEqual(R.configPathFrom([], { [R.CONFIG_ENV]: '/b/config.yaml' }, '/src'), '/b/config.yaml');
    assert.strictEqual(R.configPathFrom([], {}, '/src'), path.join('/src', 'config.yaml'));
});

test('BindAddress: missing or 0.0.0.0 means every interface, and says so', () => {
    for (const v of [undefined, null, '', '0.0.0.0']) {
        const r = R.resolveBindAddress(v, IFACES);
        assert.strictEqual(r.address, '0.0.0.0');
        assert.strictEqual(r.all, true);
    }
});

test('BindAddress: an IPv4 address is used as written', () => {
    assert.deepStrictEqual(R.resolveBindAddress('10.42.0.1', {}), { address: '10.42.0.1', all: false, source: 'configured address' });
});

test('BindAddress: an interface name resolves to its IPv4 address, or null until it has one', () => {
    const r = R.resolveBindAddress('wlan0', IFACES);
    assert.strictEqual(r.address, '10.42.0.1');
    assert.strictEqual(r.cidr, '10.42.0.1/24');
    assert.strictEqual(R.resolveBindAddress('wlan1', IFACES), null, 'IPv6 only is not an address a Pico can use');
    assert.strictEqual(R.resolveBindAddress('nope0', IFACES), null);
    assert.strictEqual(R.resolveBindAddress('lo', IFACES), null, 'never loopback');
});

test('networkOf gives the subnet a firewall rule should allow', () => {
    assert.strictEqual(R.networkOf('10.42.0.1/24'), '10.42.0.0/24');
    assert.strictEqual(R.networkOf('10.3.177.167/16'), '10.3.0.0/16');
    assert.strictEqual(R.networkOf('192.168.4.130/25'), '192.168.4.128/25');
    assert.strictEqual(R.networkOf('garbage'), null);
});

test('detectBindInterface prefers the WiFi interface, then the default route, then nothing', () => {
    assert.strictEqual(R.detectBindInterface(IFACES, 'eth0'), 'wlan0', 'a Pi hosting the Pico AP must not pick its wired uplink');
    const wired = { eth0: IFACES.eth0, lo: IFACES.lo };
    assert.strictEqual(R.detectBindInterface(wired, 'eth0'), 'eth0');
    assert.strictEqual(R.detectBindInterface(wired, null), null);
    assert.strictEqual(R.detectBindInterface({ lo: IFACES.lo }, 'eth0'), null);
});

test('StateFile records firmware per board, atomically, and survives a reconnect cycle', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'rsp-state-'));
    const file = path.join(dir, 'state.json');
    const s = new R.StateFile(file, fs, () => new Date('2026-11-24T10:00:00Z'));
    s.connected('Blinds_pico', { serial: 'e6614103e71d2c2f', fw: '1.0.0', hash: '0123456789abcdef', protocol: 'v1', peer: '10.42.0.17:5000' });
    let read = R.readState(file);
    assert.deepStrictEqual(read.picos.Blinds_pico, {
        serial: 'e6614103e71d2c2f', firmware: '1.0.0', hash: '0123456789abcdef', protocol: 'v1',
        peer: '10.42.0.17:5000', connected: true, since: '2026-11-24T10:00:00.000Z'
    });
    assert.ok(!fs.existsSync(file + '.tmp'), 'the temp file is renamed away');
    s.disconnected('Blinds_pico');
    read = R.readState(file);
    assert.strictEqual(read.picos.Blinds_pico.connected, false);
    assert.strictEqual(read.picos.Blinds_pico.firmware, '1.0.0', 'the last known version stays visible while a board is away');
    s.connected('Blinds_pico', { serial: 'e6614103e71d2c2f', fw: '1.0.1', hash: 'ffff', protocol: 'v1' });
    s.allDisconnected();
    assert.strictEqual(R.readState(file).picos.Blinds_pico.connected, false);
});

test('StateFile strips anything a board could use to forge output', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'rsp-state-'));
    const file = path.join(dir, 'state.json');
    const s = new R.StateFile(file);
    s.connected('p', { serial: 'x', fw: '1.0\nservice   active\u001b[31m', hash: 'h'.repeat(500), protocol: 'v1' });
    const p = R.readState(file).picos.p;
    assert.ok(!/[\n\u001b]/.test(p.firmware));
    assert.strictEqual(p.hash.length, 64);
});

test('StateFile never throws when the file cannot be written', () => {
    const s = new R.StateFile('/nonexistent-dir/state.json');
    let seen = null; s.onError = (e) => { seen = e; };
    s.connected('p', { serial: 'x', fw: '1', hash: 'h', protocol: 'v1' });
    assert.ok(seen);
    assert.strictEqual(R.readState('/nonexistent-dir/state.json'), null);
});

test('sharePtyWithGroup hands the port to the service group, read-write, nobody else', () => {
    const calls = [];
    R.sharePtyWithGroup('/dev/pts/3', { chownSync: (...a) => calls.push(['chown', ...a]), chmodSync: (...a) => calls.push(['chmod', ...a]) }, { uid: 999, gid: 990 });
    assert.deepStrictEqual(calls, [['chown', '/dev/pts/3', 999, 990], ['chmod', '/dev/pts/3', 0o660]]);
});

// --- Phase B: firmware identity ------------------------------------------------------

test('firmwareHash covers firmware.json and every file it lists, and is null when one is missing', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'rsp-fw-'));
    fs.writeFileSync(path.join(dir, 'firmware.json'), '{"files": ["main.py", "lib.py"]}');
    fs.writeFileSync(path.join(dir, 'main.py'), 'import lib\n');
    assert.strictEqual(R.firmwareHash(dir), null);
    fs.writeFileSync(path.join(dir, 'lib.py'), 'x = 1\n');
    const base = R.firmwareHash(dir);
    assert.match(base, /^[0-9a-f]{16}$/);
    assert.deepStrictEqual(R.firmwareFiles(dir), ['firmware.json', 'main.py', 'lib.py']);
    fs.writeFileSync(path.join(dir, 'lib.py'), 'x = 2\n');
    assert.notStrictEqual(R.firmwareHash(dir), base, 'a change in an imported file must change the hash');
    fs.writeFileSync(path.join(dir, 'lib.py'), 'x = 1\n');
    assert.strictEqual(R.firmwareHash(dir), base);
    fs.writeFileSync(path.join(dir, 'stray.py'), '# not listed\n');
    assert.strictEqual(R.firmwareHash(dir), base, 'only listed files count');
});

// --- Phase D: the key store -----------------------------------------------------------

const K1 = 'aa'.repeat(32), K2 = 'bb'.repeat(32);

test('parseSecrets reads serial: key lines and ignores everything that is not exactly that', () => {
    const m = R.parseSecrets([
        '# remote-serial-pico device secrets',
        `e6614103e71d2c2f: '${K1}'`,
        `E66164084319422C: ${K2}`,
        `1234567890123456: '${K1}'`,            // all digits: a YAML parser would make this a number
        'e661aaaaaaaaaaaa: tooshort',
        `not-a-serial: ${K1}`,
        '',
    ].join('\n'));
    assert.deepStrictEqual([...m.keys()], ['e6614103e71d2c2f', 'e66164084319422c', '1234567890123456']);
    assert.strictEqual(m.get('e6614103e71d2c2f').toString('hex'), K1);
    assert.strictEqual(m.get('e66164084319422c').length, 32);
});

test('SecretStore picks up a newly provisioned or re-keyed board without a restart', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'rsp-keys-'));
    const file = path.join(dir, 'pico_secrets.yaml');
    fs.writeFileSync(file, '# empty\n');
    const store = new R.SecretStore(file);
    assert.strictEqual(store.get('e6614103e71d2c2f'), null);
    fs.writeFileSync(file, `e6614103e71d2c2f: '${K1}'\n`);
    fs.utimesSync(file, new Date(), new Date(Date.now() + 2000));
    assert.strictEqual(store.get('E6614103E71D2C2F').toString('hex'), K1, 'lookup is case-insensitive');
    fs.writeFileSync(file, `e6614103e71d2c2f: '${K2}'\n`);
    fs.utimesSync(file, new Date(), new Date(Date.now() + 4000));
    assert.strictEqual(store.get('e6614103e71d2c2f').toString('hex'), K2, 'a rotated key replaces the old one');
});

test('SecretStore with no readable file knows no board, and says why', () => {
    const store = new R.SecretStore('/nonexistent/pico_secrets.yaml');
    let seen = null; store.onError = (e) => { seen = e; };
    assert.strictEqual(store.get('e6614103e71d2c2f'), null);
    assert.ok(seen);
});

test('makePtyRaw puts a port in raw mode with no echo (issue #39)', () => {
    const calls = [];
    R.makePtyRaw('/dev/pts/7', (cmd, args) => calls.push([cmd, ...args]));
    assert.deepStrictEqual(calls, [['/bin/stty', '-F', '/dev/pts/7', 'raw', '-echo']]);
});

// --- Phase F: what an update sends --------------------------------------------------

test('firmwareBundle carries every hashed file with its sha256, and never boot.py', () => {
    const real = path.join(__dirname, '..', 'pico');
    const bundle = R.firmwareBundle(real);
    assert.strictEqual(bundle.hash, R.firmwareHash(real), 'the board will report exactly this after installing it');
    assert.strictEqual(bundle.files[0].name, 'firmware.json');
    const manifest = JSON.parse(fs.readFileSync(path.join(real, 'firmware.json'), 'utf8'));
    assert.deepStrictEqual(bundle.files.map(f => f.name), ['firmware.json', ...manifest.files]);
    assert.deepStrictEqual(manifest.usb_only, ['boot.py']);
    assert.ok(!bundle.files.some(f => f.name === 'boot.py' || f.name === 'config.json'), 'the recovery path and the secrets are never sent');
    for (const f of bundle.files) {
        assert.strictEqual(f.sha256, require('node:crypto').createHash('sha256').update(f.data).digest('hex'));
        assert.ok(f.data.length > 0 && f.data.length < 128 * 1024, `${f.name} fits the board's per-file limit`);
    }
    assert.strictEqual(R.firmwareBundle(path.join(os.tmpdir(), 'no-such-firmware')), null);
});

test('UpdateGate: one board at a time, and the next only once the updated one is back on the new firmware', () => {
    const log = [];
    const g = new R.UpdateGate({ enabled: true, log: (level, msg) => log.push(`${level}: ${msg}`) });
    const old = { hash: 'aaaa' }, NEW = 'bbbb';
    assert.strictEqual(g.offer('A', old), true);
    assert.strictEqual(g.offer('B', old), false, 'B waits while A is being updated');
    g.finished('A', true, { from: 'aaaa', to: NEW });
    assert.strictEqual(g.offer('B', old), false, 'review of #36: B still waits while A restarts on the new firmware');
    assert.ok(log.some(l => /B needs one, but A has not come back from its update yet/.test(l)), log.join('\n'));
    assert.strictEqual(g.back('A', { hash: NEW }, NEW), 'aaaa', 'A is back on the new firmware: the update completed');
    assert.strictEqual(g.offer('B', old), true, 'now B may go');
});

test('UpdateGate: a board that comes back on its old firmware (rolled back) is logged and frees the slot', () => {
    const log = [];
    const g = new R.UpdateGate({ enabled: true, log: (level, msg) => log.push(`${level}: ${msg}`) });
    g.offer('A', { hash: 'aaaa' });
    g.finished('A', true, { from: 'aaaa', to: 'bbbb' });
    assert.strictEqual(g.back('A', { hash: 'aaaa' }, 'bbbb'), null, 'not a completed update');
    assert.ok(log.some(l => /^error: .*A came back on hash aaaa, not the new firmware \(bbbb\); boot.py most likely rolled it back/.test(l)), log.join('\n'));
    assert.strictEqual(g.offer('B', { hash: 'aaaa' }), true, 'the slot is free again');
});

test('UpdateGate: a board that never comes back keeps the others waiting; a failed update frees the slot at once', () => {
    const g = new R.UpdateGate({ enabled: true });
    g.offer('A', { hash: 'aaaa' });
    g.finished('A', true, { from: 'aaaa', to: 'bbbb' });
    for (let i = 0; i < 3; i++) assert.strictEqual(g.offer('B', { hash: 'aaaa' }), false, 'A never returned: updates stay paused');
    const h = new R.UpdateGate({ enabled: true });
    h.offer('A', { hash: 'aaaa' });
    h.finished('A', false, 'rejected');
    assert.strictEqual(h.offer('B', { hash: 'aaaa' }), true, 'a rejected update does not hold the others up');
});

test('UpdateGate: at most maxAttempts offers per board; an operator allows one board once; cancel undoes an offer', () => {
    const g = new R.UpdateGate({ enabled: true, maxAttempts: 2 });
    for (let i = 0; i < 2; i++) { assert.strictEqual(g.offer('A', { hash: 'aaaa' }), true); g.finished('A', false, 'nope'); }
    assert.strictEqual(g.offer('A', { hash: 'aaaa' }), false, 'no update loops');
    g.back('A', { hash: 'bbbb' }, 'bbbb');
    assert.strictEqual(g.offer('A', { hash: 'aaaa' }), true, 'a board seen on the current firmware starts counting again');

    const off = new R.UpdateGate({ enabled: false });
    assert.strictEqual(off.offer('A', { hash: 'aaaa' }), false, 'updates are off by default');
    off.allow('A');
    assert.strictEqual(off.offer('B', { hash: 'aaaa' }), false, 'only the board that was allowed');
    assert.strictEqual(off.offer('A', { hash: 'aaaa' }), true);
    off.finished('A', false, 'nope');
    assert.strictEqual(off.offer('A', { hash: 'aaaa' }), false, 'allowed once, not forever');

    const c = new R.UpdateGate({ enabled: true, maxAttempts: 1 });
    assert.strictEqual(c.offer('A', { hash: 'aaaa' }), true);
    c.cancel('A');
    assert.strictEqual(c.offer('A', { hash: 'aaaa' }), true, 'a cancelled offer neither holds the slot nor uses up an attempt');
});

test('UpdateGate: a board whose "installed" reply was lost but which is back on the new firmware is reported as complete', () => {
    const log = [];
    const g = new R.UpdateGate({ enabled: true, log: (level, msg) => log.push(`${level}: ${msg}`) });
    assert.strictEqual(g.offer('A', { hash: 'aaaa' }), true);
    // no finished(): the reply never arrived
    assert.strictEqual(g.back('A', { hash: 'bbbb' }, 'bbbb'), 'aaaa', 'it runs the new firmware, so the update completed');
    assert.strictEqual(g.offer('B', { hash: 'aaaa' }), true, 'and the slot is free');
    assert.ok(!log.some(l => /^error/.test(l)), log.join('\n'));

    // Back on the old firmware with no reply: the transfer never finished. Not a rollback, no error, slot freed.
    const h = new R.UpdateGate({ enabled: true, log: (level, msg) => log.push(`${level}: ${msg}`) });
    h.offer('A', { hash: 'aaaa' });
    assert.strictEqual(h.back('A', { hash: 'aaaa' }, 'bbbb'), null);
    assert.ok(!log.some(l => /rolled it back/.test(l)), 'not reported as a rollback');
    assert.strictEqual(h.offer('B', { hash: 'aaaa' }), true);
});

// --- the handshake deadline ---------------------------------------------------

function fakeTimers() {
    const t = { now: 0, pending: [] };
    t.set = (fn, ms) => { const h = { at: t.now + ms, fn }; t.pending.push(h); return h; };
    t.clear = (h) => { t.pending = t.pending.filter(x => x !== h); };
    t.advance = (ms) => {
        const end = t.now + ms;
        for (;;) {
            t.pending.sort((a, b) => a.at - b.at);
            const next = t.pending[0];
            if (!next || next.at > end) break;
            t.pending.shift();
            t.now = next.at;
            next.fn();
        }
        t.now = end;
    };
    return t;
}

function guard(t, state, expired) {
    return R.guardHandshake({
        timeoutMs: 10000, isDone: () => state.registered, isUpdating: () => state.updating,
        onExpired: () => expired.push(t.now), setTimer: t.set, clearTimer: t.clear,
    });
}

test('guardHandshake: a connection that never registers is closed after the timeout', () => {
    const t = fakeTimers(), expired = [];
    guard(t, { registered: false, updating: false }, expired);
    t.advance(9999);
    assert.deepEqual(expired, []);
    t.advance(1);
    assert.deepEqual(expired, [10000]);
});

test('guardHandshake: a connection that registers in time is left alone', () => {
    const t = fakeTimers(), expired = [], state = { registered: false, updating: false };
    guard(t, state, expired);
    t.advance(3000);
    state.registered = true;
    t.advance(60000);
    assert.deepEqual(expired, []);
});

test('guardHandshake: a firmware update longer than the timeout is not cut off (bench, 2026-12-09)', () => {
    // 104 KB took 13 s on the office WiFi; the Pi closed the socket at 10 s.
    const t = fakeTimers(), expired = [], state = { registered: false, updating: false };
    guard(t, state, expired);
    t.advance(1000);
    state.updating = true;          // update starts 1 s in
    t.advance(13000);               // and is still running at 14 s
    assert.deepEqual(expired, [], 'not closed during the update');
    state.updating = false;         // verified; the board restarts, or registers on its old firmware
    t.advance(16000);
    assert.deepEqual(expired, [20000], 'the deadline still applies once the update is over (next check)');
});

test('guardHandshake: cancelling stops the timer', () => {
    const t = fakeTimers(), expired = [];
    const cancel = guard(t, { registered: false, updating: false }, expired);
    cancel();
    cancel();                       // twice is fine
    t.advance(60000);
    assert.deepEqual(expired, []);
    assert.equal(t.pending.length, 0);
});

test('makeTlsCertificate: the serial number is minimal DER whatever the random bytes are', (t) => {
    const crypto = require('node:crypto');
    // A first byte of 00 followed by one below 0x80 is "illegal padding" to
    // OpenSSL (~1 install in 256 before); 0x80 and up would be negative.
    for (const first of [0x00, 0x01, 0x3f, 0x7f, 0x80, 0xbf, 0xff]) {
        const real = crypto.randomBytes;
        t.mock.method(crypto, 'randomBytes', (n) => (n === 16 ? Buffer.alloc(16, first === 0x00 ? 0x05 : 0x00).fill(first, 0, 1) : real(n)));
        const { certPem } = R.makeTlsCertificate();
        crypto.randomBytes.mock.restore();
        const x = new crypto.X509Certificate(certPem);   // throws on bad DER
        assert.strictEqual(x.serialNumber.length, 32, `first random byte ${first.toString(16)}: 16 bytes, no padding`);
        assert.ok(parseInt(x.serialNumber.slice(0, 2), 16) >= 0x40 && parseInt(x.serialNumber.slice(0, 2), 16) < 0x80, x.serialNumber);
    }
});

test('PerKeyThrottle: once per interval per key, counting what it held back, and forgetting quiet keys', () => {
    let now = 0;
    const th = new R.PerKeyThrottle({ intervalMs: 1000, now: () => now });
    assert.strictEqual(th.take('10.0.0.5'), 0, 'first failure is reported');
    now = 1; assert.strictEqual(th.take('10.0.0.5'), null);
    now = 2; assert.strictEqual(th.take('10.0.0.5'), null);
    now = 3; assert.strictEqual(th.take('10.0.0.6'), 0, 'another address has its own allowance');
    now = 1000; assert.strictEqual(th.take('10.0.0.5'), 2, 'next report says how many were held back');
    now = 1001; assert.strictEqual(th.take('10.0.0.5'), null);
    now = 5000; assert.strictEqual(th.take('10.0.0.7'), 0);
    assert.deepStrictEqual([...th.seen.keys()], ['10.0.0.7'], 'addresses quiet for two intervals are dropped');
    // A board retrying every 1.5 s for an hour, with a 5 minute interval: 12 lines, not 2,400.
    const real = new R.PerKeyThrottle({ now: () => now });
    let lines = 0;
    for (now = 0; now < 3600 * 1000; now += 1500) if (real.take('10.0.0.9') !== null) lines++;
    assert.strictEqual(lines, 12);
});

test('trackPeerAddresses: a client that rejects the certificate is still named by its address', async () => {
    const tls = require('node:tls');
    const mine = R.makeTlsCertificate(), other = R.makeTlsCertificate();
    const server = tls.createServer({ cert: mine.certPem, key: mine.keyPem });
    const peerAddress = R.trackPeerAddresses(server);
    const named = [];
    server.on('tlsClientError', (err, socket) => named.push(peerAddress(socket)));
    await new Promise((res) => server.listen(0, '127.0.0.1', res));
    try {
        for (let i = 0; i < 5; i++) {
            await new Promise((res) => {
                // Pinned to another Pi's certificate: aborts the handshake, as a board does.
                const c = tls.connect({ port: server.address().port, host: '127.0.0.1', ca: other.certPem, servername: 'remote-serial-pico' });
                c.on('error', () => { c.destroy(); res(); });
                c.on('secureConnect', () => { c.end(); res(); });
            });
        }
        for (let i = 0; i < 50 && named.length < 5; i++) await new Promise((r) => setTimeout(r, 10));
        assert.deepStrictEqual(named, Array(5).fill('127.0.0.1'));
    } finally {
        server.close();
    }
    assert.strictEqual(peerAddress(null), 'an unknown address');
});
