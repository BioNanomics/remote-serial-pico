import gc
import network
import os
import socket
import select
import ssl
import binascii
import time
import json
import machine
from machine import UART, Pin, WDT
import auth
import control
import update
import wifi_store
from net_util import (safe_decode, send_all, firmware_hash, Backoff,
                      HeartbeatMonitor, PicoLink, RegistrationRefused)

# Reported to the Pi in REGISTER (docs/protocol.md), together with a hash of
# every firmware file on this board (firmware.json lists them), so
# `remote-serial-pico status` and the logs can say which firmware each board
# runs without anyone walking over to it. Bumped on main once a change that
# ships to a board is merged, not in the pull request (the hash already tells
# unreleased builds apart).
FIRMWARE_VERSION = '1.1.0'
FIRMWARE_HASH = firmware_hash()

# Load network configuration
def read_config():
    with open('config.json', 'r') as f:
        return json.load(f)

config = read_config()
# WIFI_SSID / WIFI_PASSWORD (the Pi's WiFi, as the deployer wrote it) are read
# by wifi_store together with the networks added on the setup page.
IP_ADDRESS    = config['IP_ADDRESS']
TCP_PORT      = config['PORT']
PICO_ID       = config['PICO_ID']
# The per-device secret the Pi wrote when this board was provisioned over USB.
# Never printed. Without it the Pi refuses the board (docs/protocol.md,
# "Authentication"); plugging the board into the Pi again gives it a new one.
DEVICE_KEY    = auth.unhex(config.get('KEY') or '')
if DEVICE_KEY is not None and len(DEVICE_KEY) != auth.KEY_LEN:
    DEVICE_KEY = None
if DEVICE_KEY is None:
    print("[MAIN] No device key in config.json; the Pi will refuse this board until it is provisioned")

# Phase G: the link to the Pi is TLS, and the only certificate this board
# trusts is the Pi's own, which the Pi wrote here over USB (base64 of the DER
# bytes). It is its own CA, so no other server can pass. There is no clear-text
# fallback: without it the board does not connect at all. The certificate is
# valid 2000-2099 because the board has no clock.
TLS_NAME = 'remote-serial-pico'
try:
    TLS_CERT = binascii.a2b_base64(config.get('TLS_CERT') or '') or None
except Exception:
    TLS_CERT = None
if TLS_CERT is None:
    print("[MAIN] No TLS certificate in config.json; this board cannot reach the Pi until it is plugged into it")

# Initialize UART and onboard LED. The serial settings are 19200 8N1 unless a
# `uart set ... --save` control command stored others in config.json; settings
# changed without --save last only until the next reset, so a wrong baud rate
# is undone by a power cycle (issue #19 Phase E).
try:
    UART_SETTINGS = control.uart_settings(None, config.get('UART'))
except ValueError as e:
    print(f"[UART] Ignoring bad UART settings in config.json ({e}); using the defaults")
    UART_SETTINGS = control.uart_settings(None)

uart1 = UART(1, UART_SETTINGS['baud'])

# Bigger buffers than the 256-byte defaults: 4 KB is about 2 s of traffic at
# 19200 baud, so neither direction has to wait on the other inside one pass
# of the relay loop. The buffers alone do not make writes complete, see
# uart_write_all(). Kept on every re-init, `uart set` included.
def apply_uart(settings):
    uart1.init(settings['baud'], bits=settings['bits'], parity=settings['parity'],
               stop=settings['stop'], tx=4, rx=5, txbuf=4096, rxbuf=4096)
    print(f"[UART] Serial link is {control.describe_uart(settings)}")

apply_uart(UART_SETTINGS)
# poll() hands back the UART object itself on the Pico, its file descriptor in
# the simulator (CPython); the relay loop recognises either.
UART_FD = uart1.fileno() if hasattr(uart1, 'fileno') else None
led = Pin("LED", Pin.OUT)

# Counters for the `status` control command.
BOOT_TIME = time.time()
stats = {'connections': 0, 'uart_rx_bytes': 0, 'uart_tx_bytes': 0, 'uart_errors': 0}

# Hardware watchdog: if the main loop ever stops calling wdt.feed() -- a true
# hang that no try/except can catch, e.g. blocked forever inside a driver call
# -- the RP2040 resets itself instead of staying dark until someone notices.
# 8388 ms is the RP2040 watchdog's own maximum; there is no larger timeout to
# ask for. Every place this program can wait is bounded to well under that:
# socket calls by SOCKET_TIMEOUT, the relay loop by POLL_TIMEOUT_MS, and
# longer sleeps go through sleep_fed() so they keep feeding it.
WATCHDOG_TIMEOUT_MS = 8388

# Boot grace before the watchdog starts. The RP2040 watchdog cannot be
# stopped once armed, and PicoScriptDeployer.py copies files with rshell,
# which interrupts main.py and takes far longer than 8 s. Armed at once, the
# watchdog reset the board in the middle of the copy (three failed deploys in
# a row on the bench, 2026-12-01). The deployer starts within a second or two
# of the board appearing, so its Ctrl-C lands in this sleep, main.py stops
# here, and no watchdog is running while files are copied.
BOOT_GRACE_S = config.get('BOOT_GRACE_S', 5)
if BOOT_GRACE_S:
    print(f"[Boot] Watchdog starts in {BOOT_GRACE_S} s")
    time.sleep(BOOT_GRACE_S)
wdt = WDT(timeout=WATCHDOG_TIMEOUT_MS)

# No socket call may block longer than this, so a stalled network turns into
# an OSError and a reconnect rather than a watchdog reboot.
SOCKET_TIMEOUT = 5

# How long one pass of the relay loop waits for TCP data before checking the
# UART again. UART -> server latency is at most this; server -> UART latency
# is near zero because poll() wakes the instant data arrives.
POLL_TIMEOUT_MS = 50

def sleep_fed(seconds):
    """time.sleep() that keeps the watchdog fed.

    A plain sleep longer than the watchdog window reboots the board. The
    reconnect backoff sleeps up to 30 s, so it must go through here.
    """
    while seconds > 0:
        wdt.feed()
        check_trial()
        step = min(seconds, 1)
        time.sleep(step)
        seconds -= step
    wdt.feed()

# New firmware stays on trial until it registers with the Pi (update.confirm()).
# boot.py rolls it back after MAX_BOOTS starts that did not get that far, but it
# only sees starts: firmware that runs and never registers would stay on trial
# forever. So a start that has not registered within TRIAL_REGISTER_S ends in a
# restart, which boot.py counts (review of #36). It is checked at every new
# connection and in every wait (sleep_fed), so it also fires while the Pi is
# unreachable. The trade-off: three of these, about 15 minutes, also roll back a
# good board if the Pi is down that long right after an update; the Pi offers
# the update again when it returns.
TRIAL_REGISTER_S = config.get('TRIAL_REGISTER_S', 300)
ON_TRIAL = update.on_trial()    # read once: only a reset can start a new trial

def check_trial():
    if ON_TRIAL and time.time() - BOOT_TIME > TRIAL_REGISTER_S:
        print(f"[OTA] New firmware has not registered in {TRIAL_REGISTER_S} s; restarting")
        time.sleep(0.5)   # let the message leave the UART
        machine.reset()

def blink_led():
    led.off()
    time.sleep(0.1)
    led.on()
    time.sleep(0.1)

# Milliseconds for short timings. time.time() on the Pico has whole seconds
# only; the simulator (CPython) has no ticks functions.
try:
    ticks_ms, ticks_diff = time.ticks_ms, time.ticks_diff
except AttributeError:
    ticks_ms = lambda: int(time.monotonic() * 1000)
    ticks_diff = lambda a, b: a - b

# Traffic is shown by turning the LED off briefly. blink_led() used to do it
# by sleeping 200 ms on every message, which held each reply back by that
# long: a single byte took 250-330 ms there and back (issue #39). Now the LED
# goes off and the relay loop turns it back on once ACTIVITY_FLASH_MS has
# passed, without ever waiting.
ACTIVITY_FLASH_MS = 60
flash_started = None

def flash_activity():
    global flash_started
    led.off()
    flash_started = ticks_ms()

def end_activity_flash():
    global flash_started
    if flash_started is not None and ticks_diff(ticks_ms(), flash_started) >= ACTIVITY_FLASH_MS:
        flash_started = None
        led.on()

# WiFi. The original firmware called wlan.connect() once, unguarded. On the
# very first boot after a flash the CYW43 radio is not ready yet and that call
# throws OSError EPERM every time (seen on two boards, 2026-09-11), leaving
# the board frozen at the REPL. A soft reset does not clear the radio; only a
# hardware reset does. So: retry with backoff, and if the radio still will not
# join after WIFI_RESET_AFTER attempts, reset the hardware ourselves.
WIFI_JOIN_TIMEOUT = 20    # seconds to wait for one join attempt to complete
WIFI_RESET_AFTER = 5      # failed joins in a row before a hardware reset

# Setup mode (issue #41). What a board does when none of its networks works
# depends on its security level, which the Pi's config.yaml sets when the board
# is provisioned over USB: 'high' (the default) keeps trying, exactly as before;
# 'secure' and 'open' start a setup network after WIFI_ROUNDS_BEFORE_SETUP
# rounds through every saved network. If nobody uses the setup page within
# SETUP_TIMEOUT_S, the board restarts and tries its networks again, so a board
# that started before the office WiFi came back (a power cut) recovers by
# itself. Losing the Pi never starts setup mode: only WiFi failures count.
SECURITY = wifi_store.level(config)
WIFI_ROUNDS_BEFORE_SETUP = config.get('WIFI_ROUNDS_BEFORE_SETUP', 3)
SETUP_TIMEOUT_S = config.get('SETUP_TIMEOUT_S', 600)
wifi = wifi_store.Store()

wlan = network.WLAN(network.STA_IF)
wifi_backoff = Backoff(base=1, cap=30)


class RadioError(Exception):
    """The radio itself refused (as opposed to a network that did not answer)."""


def join_wifi(ssid, password):
    """One join attempt. Returns once connected, raises otherwise."""
    try:
        wlan.active(True)
        wlan.connect(ssid, password)
    except OSError as e:
        raise RadioError(e)
    deadline = time.time() + WIFI_JOIN_TIMEOUT
    while not wlan.isconnected():
        status = wlan.status()
        if status < 0:
            # STAT_CONNECT_FAIL / STAT_NO_AP_FOUND / STAT_WRONG_PASSWORD
            raise OSError(f"join failed, status {status}")
        if time.time() > deadline:
            raise OSError("join timed out")
        wdt.feed()
        blink_led()


def wifi_joined():
    print(f"[WiFi] Connected! IP: {wlan.ifconfig()[0]}")
    # Power saving off. With the default (PM_PERFORMANCE) the radio
    # dozes between beacons and, on the office WiFi and on a phone
    # hotspot, frames addressed to the Pico were lost: its SYN reached
    # the Pi, the Pi's SYN-ACK never reached it (bench test 2026-12-01,
    # docs/bench-test-2026-11.md). It only takes effect after the join.
    try:
        wlan.config(pm=getattr(network.WLAN, "PM_NONE", 0xa11140))
        print(f"[WiFi] Power saving off (pm={hex(wlan.config('pm'))})")
    except Exception as e:
        print(f"[WiFi] Could not turn power saving off: {e}")
    led.off()
    wifi_backoff.reset()


def setup_mode():
    """Run the setup network until someone gives the board a network that
    works. Returns joined; restarts the board if nobody uses it in time."""
    import portal   # only now: a board that never needs setup mode never spends RAM on it
    ssid = portal.ssid_for(PICO_ID)
    passcode = wifi.passcode(config) if SECURITY == 'secure' else None
    print(f"[SETUP] Starting setup network {ssid} ({SECURITY}); page at http://{portal.AP_IP}/")
    try: wlan.active(False)
    except Exception: pass
    page = portal.Portal(wifi, config, SECURITY,
                         {'id': PICO_ID, 'firmware': FIRMWARE_VERSION, 'pi': f"{IP_ADDRESS}:{TCP_PORT}"},
                         portal.StationJoin(wlan, WIFI_JOIN_TIMEOUT),
                         done_grace_s=config.get('SETUP_DONE_GRACE_S', portal.DONE_GRACE_S))
    def feed():
        wdt.feed()
        check_trial()
    try:
        result = portal.run(page, network.WLAN(network.AP_IF), ssid, passcode, feed,
                            http_port=config.get('SETUP_HTTP_PORT', 80),
                            dns_port=config.get('SETUP_DNS_PORT', 53),
                            timeout_s=SETUP_TIMEOUT_S)
    except Exception as e:
        print(f"[SETUP] The setup network failed: {e}; restarting")
        time.sleep(0.5)
        machine.reset()
    if result == 'connected' and wlan.isconnected():
        wifi_joined()
        return
    print(f"[SETUP] Nobody used the setup page for {SETUP_TIMEOUT_S} s; restarting to try the saved networks again")
    time.sleep(0.5)   # let the message leave the UART
    machine.reset()


def connect_wifi():
    """Join WiFi. Returns only once connected."""
    if wifi_store.take_setup_request():
        if SECURITY == 'high':
            print("[SETUP] Setup mode was requested, but this board's security level is high: no setup network")
        else:
            print("[SETUP] Setup mode was requested over USB")
            return setup_mode()
    failures = 0          # joins that failed
    radio_errors = 0      # times the radio itself refused
    rounds = 0            # passes through every saved network that all failed
    while True:
        candidates = wifi.candidates(config)
        if not candidates:
            print("[WiFi] No WiFi network is configured")
        for ssid, password in candidates:
            wdt.feed()
            try:
                print(f"[WiFi] Connecting to SSID: {ssid}")
                join_wifi(ssid, password)
                try:
                    wifi.mark_last(ssid)
                except OSError as e:
                    print(f"[WiFi] Could not record {ssid!r} as the last network: {e}")
                wifi_joined()
                return
            except RadioError as e:
                radio_errors += 1
                failures += 1
                print(f"[WiFi] Join attempt {failures} failed: radio error {e}")
                if radio_errors >= WIFI_RESET_AFTER:
                    print("[WiFi] Radio will not join; hardware reset")
                    time.sleep(0.5)   # let the message leave the UART
                    machine.reset()
            except Exception as e:
                failures += 1
                print(f"[WiFi] Join attempt {failures} failed: {e}")
            # Power the radio down between attempts: cheapest thing that
            # might clear a wedged chip short of a full reset.
            try: wlan.active(False)
            except Exception: pass
        rounds += 1
        if SECURITY == 'high':
            # Unchanged from before setup mode existed: a wedged radio that
            # only ever times out is cleared by a hardware reset.
            if failures >= WIFI_RESET_AFTER:
                print("[WiFi] Radio will not join; hardware reset")
                time.sleep(0.5)
                machine.reset()
        elif rounds >= WIFI_ROUNDS_BEFORE_SETUP or not candidates:
            return setup_mode()
        delay = wifi_backoff.next()
        print(f"[WiFi] Retrying in {delay} second(s)...")
        sleep_fed(delay)

connect_wifi()

# Establish TCP connection to server. Backoff (1s, 2s, 4s ... capped at 30s)
# instead of a fixed 5s retry, so a Pi that is down for a while does not get
# hammered by every Pico in the building at once.
tcp_backoff = Backoff(base=1, cap=30)

def tls_wrap(sock):
    """The connected socket inside TLS, checked against the Pi's certificate.
    A context per connection: it is small, and nothing stays allocated while
    the board is offline. Collect first: a handshake needs 35-45 KB at its
    peak (docs/phase-g-encryption.md)."""
    gc.collect()
    wdt.feed()   # connect() may have used most of the watchdog window
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        # TLS 1.2 or newer, as the Pi requires. MicroPython's mbedTLS 3 has no
        # older versions to refuse and no TLSVersion; the simulator (CPython)
        # does, so it is set where it exists.
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    except AttributeError:
        pass
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(cadata=TLS_CERT)
    return ctx.wrap_socket(sock, server_hostname=TLS_NAME)

def create_tcp_connection():
    attempt = 1
    while True:
        wdt.feed()
        if TLS_CERT is None:
            # Never fall back to clear text; the Pi would refuse it anyway.
            sleep_fed(30)
            continue
        if not wlan.isconnected():
            # WiFi dropped out from under us (AP rebooted, moved out of
            # range). No point retrying TCP until it is back.
            print("[WiFi] Link lost, rejoining before TCP")
            connect_wifi()
        try:
            print(f"[TCP] Connecting to {IP_ADDRESS}:{TCP_PORT} (attempt {attempt})")
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(SOCKET_TIMEOUT)
            sock.connect((IP_ADDRESS, TCP_PORT))
            try:
                # Send short frames at once. With Nagle's algorithm a small
                # write waits until the previous one is acknowledged, and the
                # Pi delays its acknowledgements (issue #39).
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except (AttributeError, OSError):
                pass
            try:
                sock = tls_wrap(sock)
            except Exception as e:
                raise OSError(f"TLS: {e} (is this the Pi this board was plugged into?)")
            led.on()
            print("[TCP] Connected successfully (TLS, the Pi's certificate matches)")
            tcp_backoff.reset()
            return sock
        except Exception as e:
            print(f"[TCP] Connection failed: {e}")
            try: sock.close()
            except: pass
            delay = tcp_backoff.next()
            print(f"[TCP] Retrying in {delay} second(s)...")
            sleep_fed(delay)
            attempt += 1

class Board:
    """What control commands may do to this board (see control.ControlHandler)."""

    def __init__(self):
        self.reset_pending = False
        self.identify_until = 0

    def status(self):
        try: rssi = wlan.status('rssi')
        except Exception: rssi = None
        try:
            # Collect first: mem_free() alone also counts garbage not yet
            # collected, so it swung by tens of KB between readings and
            # under-reported the real headroom (Phase G bench test).
            gc.collect()
            free = gc.mem_free()
        except Exception:
            free = None
        return {
            'fw': FIRMWARE_VERSION,
            'hash': FIRMWARE_HASH,
            'uptime_s': int(time.time() - BOOT_TIME),
            'rssi': rssi,
            'free_mem': free,
            'connections': stats['connections'],
            'uart_rx_bytes': stats['uart_rx_bytes'],
            'uart_tx_bytes': stats['uart_tx_bytes'],
            'uart_errors': stats['uart_errors'],
        }

    def apply_uart(self, settings):
        apply_uart(settings)

    def save_uart(self, settings):
        # Rewrite config.json beside itself and rename, so a power cut in the
        # middle cannot leave the board without its WiFi password and key.
        saved = read_config()
        saved['UART'] = settings
        with open('config.json.tmp', 'w') as f:
            json.dump(saved, f)
        os.rename('config.json.tmp', 'config.json')
        print("[UART] Settings saved to config.json")

    def identify(self, seconds):
        self.identify_until = time.time() + seconds

    def reset_soon(self):
        self.reset_pending = True

board = Board()
controller = control.ControlHandler(board, UART_SETTINGS)

# Firmware updates (issue #19 Phase F). The Pi offers one only at
# registration, before any serial data is relayed; update.py stages and
# verifies it, and boot.py restores the previous firmware if the new one never
# registers. Anything half-received by an earlier attempt is thrown away here.
UPDATE_TIMEOUT = 90       # seconds the whole transfer may take
update.cleanup_staged()
receiver = None           # update.Receiver while an update is being received
update_refused = False    # this connection's update was turned down; ignore the rest of it

def update_failed(sock, reason):
    """Refuse the update, keep running what we have, and say why."""
    global receiver, update_refused
    if receiver is not None:
        receiver.abort()
        receiver = None
    # The Pi sends the whole update without waiting, so more files are already
    # on their way. They belong to the update just refused: without this they
    # would start a second, partial one and leave its files behind.
    update_refused = True
    print(f"[OTA] Update rejected: {reason}. Still running {FIRMWARE_VERSION} ({FIRMWARE_HASH})")
    tcp_send(sock, link.update_result(False, reason))

def tcp_send(sock, data):
    """Send all of data. Fed first, so a full SOCKET_TIMEOUT stall in here can
    never combine with another wait in the same pass to outlast the watchdog."""
    wdt.feed()
    send_all(sock, data)

def uart_write_all(data):
    """Write every byte of data to the UART.

    UART.write() with timeout=0 (the default) only takes what fits in the TX
    buffer and FIFO and returns that count; the rest was silently dropped. In
    a GP4-GP5 loopback every burst longer than 289 bytes came back cut at
    289 (bench test 2026-12-01). Loop until it is all queued, feeding the
    watchdog: a full 4 KB at 19200 baud takes about 2 s to drain."""
    mv = memoryview(data)
    while len(mv):
        n = uart1.write(mv) or 0
        mv = mv[n:]
        if not n:
            wdt.feed()
            time.sleep(0.002)

def handle_server_event(sock, heartbeat, kind, value):
    """Act on one event from PicoLink.receive(). Only 'data' touches the UART."""
    global receiver, register_deadline, update_refused, ON_TRIAL
    if kind == 'data':
        uart_write_all(value)
        stats['uart_tx_bytes'] += len(value)
        print(f"[UART] Sent to UART: {safe_decode(value)!r}")
        flash_activity()
    elif kind == 'control':
        # An authenticated command from the Pi. It is acted on here and
        # answered on the socket; nothing about it is written to the UART.
        request_id, cmd, args = value
        ok, result = controller.handle(cmd, args)
        print(f"[CTL] {cmd} {args if args else ''} -> {'ok' if ok else 'FAILED'} {result}")
        tcp_send(sock, link.control_response(request_id, ok, result))
        if board.reset_pending:
            print("[CTL] Rebooting on request")
            time.sleep(0.3)   # let the reply leave the socket
            machine.reset()
    elif kind == 'pong':
        heartbeat.pong()
        print("[TCP] Heartbeat response: PONG")
    elif kind == 'send':
        tcp_send(sock, value)
    elif kind in ('update_offer', 'update_chunk') and update_refused:
        pass                      # the tail of an update already turned down
    elif kind == 'update_offer':
        register_deadline = time.time() + UPDATE_TIMEOUT
        try:
            if value.get('commit'):
                if receiver is None:
                    raise update.UpdateError('commit with nothing staged')
                new_hash = receiver.commit(value, lambda suffix: firmware_hash(suffix=suffix))
                # Verified, every file. Only now does anything get replaced.
                tcp_send(sock, link.update_result(True, 'verified; restarting', new_hash))
                print(f"[OTA] Update verified: {FIRMWARE_HASH} -> {new_hash}. Installing and restarting")
                try:
                    receiver.apply()
                finally:
                    # Once a swap has begun, always restart: the marker and
                    # boot.py take it from here, even if it failed half way.
                    time.sleep(0.3)   # let the reply leave the socket
                    machine.reset()
            else:
                if receiver is None:
                    print(f"[OTA] The Pi is offering new firmware (running {FIRMWARE_VERSION}, {FIRMWARE_HASH})")
                    receiver = update.Receiver()
                receiver.offer(value)
        except update.UpdateError as e:
            update_failed(sock, str(e))
        except OSError as e:
            update_failed(sock, f'could not store the update: {e}')
    elif kind == 'update_chunk':
        try:
            if receiver is None:
                raise update.UpdateError('chunk with no update on offer')
            receiver.chunk(value)
        except update.UpdateError as e:
            update_failed(sock, str(e))
        except OSError as e:
            update_failed(sock, f'could not store the update: {e}')
    elif kind == 'registered':
        if receiver is not None:  # registered without finishing an update: drop what was staged
            receiver.abort()
            receiver = None
        if update.confirm():
            print("[OTA] New firmware confirmed: it registered with the Pi")
        ON_TRIAL = False
        print(f"[TCP] Registered as '{value}' (fw {FIRMWARE_VERSION}, hash {FIRMWARE_HASH}); the Pi proved it holds our key")
    elif kind == 'refused':
        raise RegistrationRefused(f'registration refused: {value}')
    elif kind == 'error':
        print(f"[TCP] Server reports error {value[0]}: {value[1]}")
    elif kind == 'ignored':
        print(f"[TCP] Ignoring opcode 0x{value:02x}, not implemented in this firmware")
    elif kind == 'close':
        raise OSError(value)

HEARTBEAT_INTERVAL = 10   # seconds between PINGs
HEARTBEAT_TIMEOUT = 5     # seconds to wait for one PONG (was 2, too tight for this wifi)
HEARTBEAT_MAX_MISSES = 3  # consecutive misses before we call the connection dead
REGISTER_TIMEOUT = 10     # seconds for the whole handshake (challenge, response, ack) before reconnecting
REFUSED_DELAY = 30        # extra seconds to wait after the Pi refused us; it will not change its mind in 1 s
RECV_SIZE = 256           # bytes per recv(); frames up to 1033 bytes arrive across several reads

def recv_buffered(s):
    """One read, plus whatever TLS has already decrypted. A TLS record can hold
    more than RECV_SIZE bytes, and the rest waits inside the TLS layer where
    poll() on the network socket cannot see it. MicroPython's TLS socket counts
    that buffer in poll() itself; CPython's (the simulator) has pending()."""
    data = s.recv(RECV_SIZE)
    pending = getattr(s, 'pending', None)
    while data and pending and pending():
        data += s.recv(RECV_SIZE)
    return data

while True:
    s = create_tcp_connection()
    poller = select.poll()
    poller.register(s, select.POLLIN)
    # The UART joins the poll once the board is registered (DATA must not be
    # sent before), so a byte from the device wakes the loop at once instead
    # of after up to POLL_TIMEOUT_MS (issue #39).
    uart_polled = False
    link = PicoLink(PICO_ID, FIRMWARE_VERSION, FIRMWARE_HASH, DEVICE_KEY)
    stats['connections'] += 1
    identify_tick = 0
    if receiver is not None:        # an update cut off by a lost connection
        receiver.abort()
        receiver = None
    update_refused = False
    check_trial()
    heartbeat = HeartbeatMonitor(HEARTBEAT_INTERVAL, HEARTBEAT_TIMEOUT,
                                 HEARTBEAT_MAX_MISSES, now=time.time())
    extra_delay = 0

    # Everything from REGISTER onwards is inside the try: any failure closes
    # the socket and reconnects, and nothing can escape the outer loop.
    try:
        print(f"[TCP] Sending REGISTER for {PICO_ID}")
        tcp_send(s, link.register_frame())
        register_deadline = time.time() + REGISTER_TIMEOUT

        while True:
            wdt.feed()
            if link.registered and not uart_polled:
                poller.register(uart1, select.POLLIN)
                uart_polled = True

            # UART -> server, as opaque DATA frames: the pty on the Pi gets
            # exactly the bytes the device sent, terminators and all. Nothing
            # is decoded on the way, so a malformed byte cannot raise here
            # (issue #19: "invalid UTF-8 doesn't disconnect"); safe_decode is
            # only used for the log line. Until REGISTER_ACK arrives the bytes
            # wait in the UART's own buffer, because DATA before the ack is
            # against the spec.
            if link.registered and uart1.any():
                try:
                    raw = uart1.read()
                except Exception as e:
                    print(f"[UART] Read error: {e}")
                    stats['uart_errors'] += 1
                    raw = None
                if raw:
                    stats['uart_rx_bytes'] += len(raw)
                    print(f"[UART] Received: {safe_decode(raw)!r}")
                    for chunk in link.data_frames(raw):
                        tcp_send(s, chunk)
                    print(f"[TCP] Sent {len(raw)} byte(s) to server")
                    flash_activity()

            # Server -> us. poll() sleeps until the socket has something or
            # POLL_TIMEOUT_MS passes, whichever is first. The decoder inside
            # PicoLink keeps partial frames between reads.
            #
            # Read before looking at hangup: when the Pi refuses a board it
            # sends the reason and closes at once, and both can show up in the
            # same poll result. Checking hangup first threw the reason away, so
            # the board never learned it was refused and reconnected every
            # second instead of backing off.
            for obj, event in poller.poll(POLL_TIMEOUT_MS):
                if obj is uart1 or obj == UART_FD:
                    continue    # read at the top of the next pass
                if event & select.POLLIN:
                    data = recv_buffered(s)
                    if data:
                        for kind, value in link.receive(data):
                            handle_server_event(s, heartbeat, kind, value)
                    elif not event & (select.POLLHUP | select.POLLERR):
                        raise OSError('server closed the connection')
                if event & (select.POLLHUP | select.POLLERR):
                    # Drain anything still buffered (a refusal) before giving up.
                    while True:
                        try:
                            data = s.recv(RECV_SIZE)
                        except OSError:
                            break
                        if not data:
                            break
                        for kind, value in link.receive(data):
                            handle_server_event(s, heartbeat, kind, value)
                    raise OSError('socket reported hangup/error')

            end_activity_flash()
            now = time.time()

            # `identify`: blink so someone can find this board in a ceiling.
            # A few toggles a second, without ever blocking the relay.
            if board.identify_until:
                if now >= board.identify_until:
                    board.identify_until = 0
                    led.on()
                    print("[CTL] identify finished")
                else:
                    identify_tick += 1
                    if identify_tick % 4 == 0:
                        led.value(not led.value())

            if not link.registered and now > register_deadline:
                raise OSError(f'no REGISTER_ACK within {REGISTER_TIMEOUT} s')

            # Heartbeat. A lost PONG is not a lost connection: this wifi drops
            # packets, and dropping the socket on the first miss made the board
            # reconnect every ~40s all day. Only give up after several in a row.
            # (Only once registered: nothing but the handshake is allowed before.)
            if not link.registered:
                pass
            elif heartbeat.ping_due(now):
                tcp_send(s, link.ping_frame())
                heartbeat.sent(now)
                print("[TCP] Sent heartbeat: PING")
            elif heartbeat.pong_overdue(now):
                if heartbeat.missed():
                    raise OSError(f'heartbeat lost: {heartbeat.misses} PONGs missed in a row')
                print(f"[TCP] Heartbeat missed {heartbeat.misses}/{HEARTBEAT_MAX_MISSES}, keeping the connection")

    except RegistrationRefused as e:
        print(f"[MAIN] {e}")
        print(f"[MAIN] Waiting {REFUSED_DELAY} s before trying again")
        extra_delay = REFUSED_DELAY
    except Exception as e:
        print(f"[MAIN] Lost connection: {e}")
        print("[MAIN] Reconnecting...")
    finally:
        try: poller.unregister(s)
        except: pass
        try: s.close()
        except: pass
        led.off()
        print("[TCP] Socket closed.")
        print(f"[MAIN] Restarting connection loop in {1 + extra_delay} second(s)...")
        sleep_fed(1 + extra_delay)
