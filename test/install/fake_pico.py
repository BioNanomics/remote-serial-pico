#!/usr/bin/env python3
"""A Pico W that is not there: authenticates and speaks wire protocol v1 to an installed PtyServer
using the firmware's own protocol code (src/pico/net_util.PicoLink and
src/pico/frame.py run unchanged on CPython), then plays Node-RED on the pty
side and checks bytes cross in both directions.

Run inside the install-test container, as the login user (who is in the
service group, which is what lets them open the port):

    python3 fake_pico.py --src <root>/app/src/pico --link-dir <root>/ports --host <bind address> \
        --tls-cert <root>/data/tls-cert.pem

The link is TLS (Phase G), and like a real board this one trusts only the
certificate it is given: the Pi's own, pinned, with the name the firmware
checks. --clear-text instead connects without TLS, the way a board on
firmware from before Phase G would, and succeeds only if the server refuses it.

Exit 0 when both directions relay byte-exact, 1 on any mismatch or timeout.
--high-bytes adds a 0x80-0xFF round trip; its result is reported but only
fails the run with --strict-high-bytes.
"""
import argparse
import os
import select
import socket
import ssl
import sys
import time
import tty


def log(msg):
    print(f'[fake-pico] {msg}', flush=True)


TLS_NAME = 'remote-serial-pico'   # the name src/pico/main.py checks


def connect(host, port, timeout, cert=None):
    deadline = time.monotonic() + timeout
    while True:
        try:
            sock = socket.create_connection((host, port), timeout=2)
            if cert is None:
                return sock
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_verify_locations(cafile=cert)    # trusts this certificate and nothing else
            return ctx.wrap_socket(sock, server_hostname=TLS_NAME)
        except ssl.SSLError as err:
            raise SystemExit(f'[fake-pico] TLS handshake with {host}:{port} failed: {err}')
        except OSError as err:
            if time.monotonic() > deadline:
                raise SystemExit(f'[fake-pico] cannot connect to {host}:{port}: {err}')
            time.sleep(0.5)


def pump(sock, link, until, timeout):
    """Read frames until until(events_so_far) is true. Answers protocol replies."""
    seen = []
    deadline = time.monotonic() + timeout
    while not until(seen):
        left = deadline - time.monotonic()
        if left <= 0:
            return seen, False
        ready, _, _ = select.select([sock], [], [], left)
        if not ready:
            continue
        chunk = sock.recv(4096)
        if not chunk:
            raise SystemExit('[fake-pico] server closed the connection')
        # TLS may hold more decrypted bytes than one recv returned; select()
        # cannot see them, so take them now.
        while getattr(sock, 'pending', lambda: 0)():
            chunk += sock.recv(4096)
        for kind, value in link.receive(chunk):
            if kind == 'send':
                sock.sendall(value)
            elif kind in ('refused', 'close'):
                raise SystemExit(f'[fake-pico] server said {kind}: {value}')
            seen.append((kind, value))
    return seen, True


def wait_for_pty(path, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            target = os.readlink(path)
            if os.path.exists(target):
                return target
        except OSError:
            pass
        time.sleep(0.1)
    raise SystemExit(f'[fake-pico] {path} never pointed at a live pty')


def read_pty(fd, n, timeout):
    got = b''
    deadline = time.monotonic() + timeout
    while len(got) < n:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        ready, _, _ = select.select([fd], [], [], left)
        if ready:
            got += os.read(fd, 4096)
    return got


def plain_program_check(sock, link, path, timeout):
    """A program that opens the port without switching it to raw mode (issue
    #39). A port in line-editing mode would hold a lone byte until a newline,
    echo the device's bytes back to the device and turn LF into CR LF."""
    ok = True
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY)   # no tty.setraw(): the port as it starts
    try:
        for frame in link.data_frames(b'\x06'):          # the device answers ACK, no newline
            sock.sendall(frame)
        got = read_pty(fd, 1, min(timeout, 3))
        if got == b'\x06':
            log('plain program: a lone byte from the device arrived on its own, unchanged')
        else:
            log(f'plain program FAIL: a lone 0x06 from the device arrived as {got!r}')
            ok = False
        seen, _ = pump(sock, link, lambda ev: any(k == 'data' for k, _ in ev), 1.0)
        echoed = b''.join(v for k, v in seen if k == 'data')
        if echoed:
            log(f'plain program FAIL: {echoed!r} was echoed back to the device')
            ok = False
        else:
            log('plain program: nothing was echoed back to the device')
        os.write(fd, b'A\n')
        seen, _ = pump(sock, link, lambda ev: sum(len(v) for k, v in ev if k == 'data') >= 2, timeout)
        got = b''.join(v for k, v in seen if k == 'data')
        if got == b'A\n':
            log('plain program -> device OK, newline unchanged')
        else:
            log(f'plain program FAIL: the device got {got!r} for b"A\\n"')
            ok = False
    finally:
        os.close(fd)
    return ok


def round_trip(sock, link, fd, to_device, from_device, timeout):
    """Node-RED writes to_device into the pty; the device answers from_device."""
    ok = True

    # pty -> PtyServer -> DATA frames -> "UART"
    os.write(fd, to_device)
    want = len(to_device)
    seen, _ = pump(sock, link,
                   lambda ev: sum(len(v) for k, v in ev if k == 'data') >= want, timeout)
    got = b''.join(v for k, v in seen if k == 'data')
    if got == to_device:
        log(f'pty -> device OK    {to_device!r}')
    else:
        log(f'pty -> device FAIL  sent {to_device!r}, device got {got!r}')
        ok = False

    # "UART" -> DATA frames -> PtyServer -> pty
    for frame in link.data_frames(from_device):
        sock.sendall(frame)
    got = read_pty(fd, len(from_device), timeout)
    if got == from_device:
        log(f'device -> pty OK    {from_device!r}')
    else:
        log(f'device -> pty FAIL  sent {from_device!r}, pty got {got!r}')
        ok = False
    return ok


def clear_text_refused(args):
    """A board from before Phase G: a clear-text REGISTER frame. The server must
    answer with nothing a board can read and hang up."""
    from net_util import PicoLink, firmware_hash
    sock = connect(args.host, args.port, 30)
    link = PicoLink(args.id, 'ci-fake', firmware_hash(args.src), bytes.fromhex(args.key) if args.key else None)
    sock.sendall(link.register_frame())
    sock.settimeout(args.timeout)
    got = b''
    try:
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            got += chunk
    except socket.timeout:
        log('FAIL: the server kept a clear-text connection open')
        return 1
    except ConnectionResetError:
        pass
    events = []
    try:
        events = list(link.receive(got))
    except Exception:
        pass
    if any(kind in ('registered', 'send') for kind, _ in events):
        log(f'FAIL: the server answered in clear text: {got[:40]!r}')
        return 1
    log(f'refused as expected: clear text, {len(got)} bytes back (a TLS alert at most), then closed')
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--src', required=True, help='directory holding net_util.py and frame.py')
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=50000)
    ap.add_argument('--id', default='c1c1c1c1c1c1c1c1', help='16 hex chars')
    ap.add_argument('--link-dir', required=True, help='symlinkDir from config.yaml')
    ap.add_argument('--timeout', type=float, default=10)
    ap.add_argument('--high-bytes', action='store_true')
    ap.add_argument('--strict-high-bytes', action='store_true')
    ap.add_argument('--key', default=None, help='device key, 64 hex characters; omit for a board with none')
    ap.add_argument('--fw-hash', default=None, help='report this firmware hash instead of the real one')
    ap.add_argument('--tls-cert', default=None, help="the Pi's certificate (PEM), as the deployer gives a board")
    ap.add_argument('--clear-text', action='store_true',
                    help='connect without TLS like pre-Phase G firmware; succeed only if the server refuses')
    ap.add_argument('--expect-refused', default=None, metavar='REASON',
                    help='succeed only if the server refuses the registration with this reason')
    args = ap.parse_args()

    sys.path.insert(0, args.src)
    from net_util import PicoLink, firmware_hash

    if args.clear_text:
        return clear_text_refused(args)
    if not args.tls_cert:
        ap.error('--tls-cert is required (or --clear-text)')
    sock = connect(args.host, args.port, 30, args.tls_cert)
    sock.settimeout(None)
    log(f'TLS {sock.version()}, {sock.cipher()[0]}; the Pi\'s certificate matches')
    key = bytes.fromhex(args.key) if args.key else None
    link = PicoLink(args.id, 'ci-fake', args.fw_hash or firmware_hash(args.src), key)
    sock.sendall(link.register_frame())
    try:
        _, ok = pump(sock, link, lambda ev: any(k == 'registered' for k, _ in ev), args.timeout)
    except SystemExit as stop:
        if args.expect_refused and f'refused: {args.expect_refused}' in str(stop):
            log(f'refused as expected: {args.expect_refused}')
            return 0
        raise
    if args.expect_refused:
        log(f'FAIL: expected to be refused ({args.expect_refused}) but {"registered" if ok else "timed out"}')
        return 1
    if not ok:
        raise SystemExit('[fake-pico] no REGISTER_ACK')
    log(f'registered as {link.name!r}; the server proved it holds the device key')

    link_path = os.path.join(args.link_dir, link.name)
    pts = wait_for_pty(link_path, args.timeout)
    log(f'{link_path} -> {pts}')

    # First a program that does not touch the port's mode, then what a serial
    # client such as Node-RED does: raw mode, no echo.
    passed = plain_program_check(sock, link, link_path, args.timeout)

    fd = os.open(link_path, os.O_RDWR | os.O_NOCTTY)
    tty.setraw(fd)

    passed &= round_trip(sock, link, fd,
                        b'#255.102.255.A=UP\r',
                        b'#255.102.255.A=OK\r\n',
                        args.timeout)
    # Bytes that look like protocol must still be plain data.
    passed &= round_trip(sock, link, fd,
                         b'PING\x7e\x01PONG\r',
                         b'\x7e\x01\x10PING\r',
                         args.timeout)

    if args.high_bytes:
        high = bytes(range(0x80, 0x100))
        high_ok = round_trip(sock, link, fd, high, high, args.timeout)
        log(f'high bytes (0x80-0xFF) {"OK" if high_ok else "NOT byte-transparent"}')
        if args.strict_high_bytes:
            passed &= high_ok
        elif not high_ok:
            print('HIGH_BYTES_FAILED', flush=True)

    os.close(fd)
    sock.close()
    log('PASS' if passed else 'FAIL')
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())
