"""Setup mode: a WiFi network of the board's own and a page to give it a new
WiFi network (issue #41).

When none of a board's networks works and its security level allows it
(wifi_store.LEVELS), main.py calls run(). The board then:

  - broadcasts Pico-Setup-<last 6 of its id>, protected by the setup passcode
    on a 'secure' board, open on an 'open' one;
  - hands out addresses (MicroPython's access point does DHCP itself, and
    names the board as the DNS server);
  - answers every DNS question with its own address, so a phone's
    captive-portal check lands on the setup page;
  - serves the setup page at http://192.168.4.1/ (the fallback address when a
    phone does not open the page by itself).

The page takes a network name and password, tries to join while the setup
network stays up, and shows the result. Only a network that worked is saved
(wifi_store.Store.remember), so a typo never replaces settings that worked.
After success the setup network shuts down and the board goes back to work.

The page can change the WiFi only: never the device key and never the Pi's
address. Joining a network does not give anyone control of the board: it still
talks to nothing until a server proves it holds the board's key.

Everything up to Portal is plain functions with no sockets, so it is tested on
a desktop (test_portal.py). run() uses the same socket and select calls as
main.py, so the desktop simulator runs it too.
"""
import select
import socket
import time

import wifi_store

AP_IP = '192.168.4.1'           # MicroPython's access point address
MAX_HEADER = 2048
MAX_BODY = 1024
MAX_FIELDS = 8
CLIENT_DEADLINE_S = 4           # a slow or silent client is dropped after this
DONE_GRACE_S = 8                # keep the setup network up so the page can show success

# The passcode fields: visible text that no phone fills in (see passcode_page).
_PLAIN = (' type="text" minlength="8" maxlength="63" autocomplete="off" autocapitalize="none"'
          ' autocorrect="off" spellcheck="false"')

# MicroPython's WLAN status codes for a failed join (network.STAT_*).
_JOIN_ERRORS = {-1: 'could not connect', -2: 'network not found', -3: 'wrong password'}


def ssid_for(device_id):
    """The setup network's name: stable per board, short enough for any phone."""
    return 'Pico-Setup-' + str(device_id)[-6:]


# --- HTTP ---------------------------------------------------------------------

def parse_request(raw):
    """(method, path, headers, body) once `raw` holds a whole request, None
    while more is needed. Raises ValueError for anything malformed or too big."""
    end = raw.find(b'\r\n\r\n')
    if end < 0:
        if len(raw) > MAX_HEADER:
            raise ValueError('header too long')
        return None
    if end > MAX_HEADER:
        raise ValueError('header too long')
    try:
        head = raw[:end].decode('utf-8')
    except Exception:
        raise ValueError('header is not text')
    lines = head.split('\r\n')
    parts = lines[0].split(' ')
    if len(parts) != 3 or parts[0] not in ('GET', 'POST', 'HEAD') or not parts[2].startswith('HTTP/'):
        raise ValueError('bad request line')
    method, target = parts[0], parts[1]
    if not target.startswith('/'):
        # An absolute URL (a proxy-style request): keep only the path.
        i = target.find('://')
        j = target.find('/', i + 3) if i >= 0 else -1
        target = target[j:] if j >= 0 else '/'
    path = target.split('?')[0].split('#')[0] or '/'
    headers = {}
    for line in lines[1:]:
        i = line.find(':')
        if i <= 0:
            raise ValueError('bad header line')
        headers[line[:i].strip().lower()] = line[i + 1:].strip()
    try:
        length = int(headers.get('content-length', '0'))
    except ValueError:
        raise ValueError('bad Content-Length')
    if length < 0 or length > MAX_BODY:
        raise ValueError('body too long')
    body = raw[end + 4:]
    if len(body) < length:
        return None
    return method, path, headers, body[:length]


def _hexval(c):
    if 48 <= c <= 57:
        return c - 48
    if 65 <= c <= 70:
        return c - 55
    if 97 <= c <= 102:
        return c - 87
    return -1


def url_decode(data):
    """application/x-www-form-urlencoded value -> str. '+' is a space, %XX a
    byte; the bytes are UTF-8, so names with spaces, accents or emoji work."""
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        c = data[i]
        if c == 43:                 # '+'
            out.append(32)
            i += 1
        elif c == 37:               # '%'
            hi = _hexval(data[i + 1]) if i + 1 < n else -1
            lo = _hexval(data[i + 2]) if i + 2 < n else -1
            if hi < 0 or lo < 0:
                raise ValueError('bad %-escape')
            out.append(hi * 16 + lo)
            i += 3
        else:
            out.append(c)
            i += 1
    try:
        return bytes(out).decode('utf-8')
    except Exception:
        raise ValueError('not UTF-8')


def parse_form(body):
    fields = {}
    if not body:
        return fields
    pairs = body.split(b'&')
    if len(pairs) > MAX_FIELDS:
        raise ValueError('too many fields')
    for pair in pairs:
        if not pair:
            continue
        i = pair.find(b'=')
        key, value = (pair, b'') if i < 0 else (pair[:i], pair[i + 1:])
        fields[url_decode(key)] = url_decode(value)
    return fields


def escape(text):
    return (str(text).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
            .replace('"', '&quot;').replace("'", '&#39;'))


def response(status, body=b'', ctype='text/html; charset=utf-8', extra=()):
    if isinstance(body, str):
        body = body.encode('utf-8')
    head = ['HTTP/1.1 ' + status, 'Content-Type: ' + ctype, 'Content-Length: %d' % len(body),
            'Cache-Control: no-store', 'Connection: close']
    head.extend(extra)
    return ('\r\n'.join(head) + '\r\n\r\n').encode('utf-8') + body


def redirect(location):
    return response('302 Found', '', extra=('Location: ' + location,))


# --- DNS ----------------------------------------------------------------------

def dns_answer(query, ip):
    """Answer one DNS query with `ip` for every name, or None to ignore it.
    Only A questions get an address; others get an empty answer, which makes
    phones fall back to A. Never raises on garbage."""
    try:
        if len(query) < 12 or query[2] & 0x80:      # too short, or a response
            return None
        if (query[4] << 8 | query[5]) < 1:            # no question
            return None
        i = 12
        while True:                                   # the question's name
            if i >= len(query):
                return None
            n = query[i]
            if n == 0:
                i += 1
                break
            if n & 0xC0:                              # a pointer, not in a question
                return None
            i += 1 + n
        if i + 4 > len(query):
            return None
        qtype = query[i] << 8 | query[i + 1]
        question = query[12:i + 4]
        answer = b''
        if qtype in (1, 255):                         # A, ANY
            answer = (b'\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x3c\x00\x04'
                      + bytes([int(x) for x in ip.split('.')]))
        flags = b'\x81\x80' if query[2] & 0x01 else b'\x80\x80'   # response, RA, RD echoed
        return (bytes(query[0:2]) + flags + b'\x00\x01' + (b'\x00\x01' if answer else b'\x00\x00')
                + b'\x00\x00\x00\x00' + bytes(question) + answer)
    except Exception:
        return None


# --- joining a network while the setup network stays up -----------------------

class StationJoin:
    """One join attempt on the board's station interface, polled from run()."""

    def __init__(self, wlan, timeout_s, now=time.time):
        self.wlan = wlan
        self.timeout_s = timeout_s
        self.now = now
        self.deadline = None

    def start(self, ssid, password):
        try:
            self.wlan.disconnect()
        except Exception:
            pass
        self.wlan.active(True)
        self.wlan.connect(ssid, password)
        self.deadline = self.now() + self.timeout_s

    def poll(self):
        """None while still trying, True once joined, else the reason it failed."""
        if self.wlan.isconnected():
            return True
        status = self.wlan.status()
        if status < 0:
            self._stop()
            return _JOIN_ERRORS.get(status, 'join failed (status %d)' % status)
        if self.now() > self.deadline:
            self._stop()
            return 'no answer from the network'
        return None

    def _stop(self):
        # A failed join does not end the attempt: the WiFi chip keeps retrying
        # the network in the background, and while it does, the setup network
        # it shares the radio with lets phones in only now and then (they
        # report "incorrect password"). Found on the bench, 2026-12-09.
        try:
            self.wlan.disconnect()
        except Exception:
            pass

    def address(self):
        try:
            return self.wlan.ifconfig()[0]
        except Exception:
            return ''


# --- the setup page -----------------------------------------------------------

_STYLE = ('body{font-family:system-ui,sans-serif;max-width:28em;margin:1.5em auto;padding:0 1em;color:#222}'
          'h1{font-size:1.3em}label{display:block;margin-top:1em;font-weight:600}'
          'input,select{width:100%;box-sizing:border-box;font-size:1.05em;padding:.5em;margin-top:.3em}'
          'button{margin-top:1.2em;width:100%;font-size:1.1em;padding:.6em}'
          '.bad{color:#b00020}.ok{color:#0a7d32}.muted{color:#666;font-size:.9em}'
          'table{border-collapse:collapse;width:100%;font-size:.9em}td{padding:.2em .4em;border-top:1px solid #ddd}')


def _page(title, body, refresh=None):
    meta = '<meta http-equiv="refresh" content="%d">' % refresh if refresh else ''
    return ('<!DOCTYPE html><html><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">' + meta +
            '<title>' + escape(title) + '</title><style>' + _STYLE + '</style></head><body>'
            + body + '</body></html>')


class Portal:
    """The setup page's state: what the person asked for and how the join is
    going. handle() turns one HTTP request into a response; tick() moves the
    join along and says when setup is finished."""

    def __init__(self, store, config, level, info, joiner, ip=AP_IP, now=time.time, log=print, done_grace_s=DONE_GRACE_S):
        self.store = store
        self.config = config
        self.level = level            # 'secure' or 'open'
        self.info = info              # {'id', 'firmware', 'pi'} shown on an 'open' board
        self.joiner = joiner
        self.ip = ip
        self.now = now
        self.log = log
        self.done_grace_s = done_grace_s
        self.join = None              # {'ssid', 'password', 'result', 'address', 'done_at'}
        self.last_error = None
        self.notice = None       # the passcode just chosen, shown once so it can be written down

    # --- requests

    def handle(self, method, path, headers, body):
        host = headers.get('host', '').split(':')[0]
        if method in ('GET', 'HEAD'):
            if host and host != self.ip:
                # A captive-portal check (captive.apple.com, connectivitycheck.
                # gstatic.com, msftconnecttest.com, ...) or any other site: send
                # the phone to the setup page.
                out = redirect('http://%s/' % self.ip)
            elif path == '/':
                out = response('200 OK', self.home())
            elif path == '/joining':
                out = response('200 OK', self.joining())
            else:
                out = redirect('http://%s/' % self.ip)
            if method == 'HEAD':
                out = out.split(b'\r\n\r\n')[0] + b'\r\n\r\n'
            return out
        try:
            form = parse_form(body)
        except ValueError:
            return response('400 Bad Request', _page('Bad request', '<p>That form could not be read.</p>'))
        if path == '/passcode':
            return self.post_passcode(form)
        if path == '/connect':
            return self.post_connect(form)
        return redirect('/')

    def must_change_passcode(self):
        return self.level == 'secure' and self.store.passcode_is_default()

    def post_passcode(self, form):
        # Only the default passcode can be replaced from the page: whoever is on
        # the setup network must not be able to change a passcode once chosen
        # (review of #45).
        if not self.must_change_passcode():
            return redirect('/')
        new, again = form.get('passcode', ''), form.get('again', '')
        if new != again:
            return response('200 OK', self.passcode_page('The two passcodes are different.'))
        if new == self.store.passcode(self.config):
            return response('200 OK', self.passcode_page('Choose a passcode other than the default.'))
        try:
            self.store.set_passcode(new)
        except ValueError as e:
            return response('200 OK', self.passcode_page('The passcode must be 8 to 63 characters.'))
        self.log('[SETUP] Setup passcode changed; it applies from the next time the setup network starts')
        self.notice = new
        return redirect('/')

    def post_connect(self, form):
        if self.must_change_passcode():
            return redirect('/')
        if self.join and self.join['result'] is None:
            return redirect('/joining')               # one join at a time
        ssid = form.get('ssid', '')
        if not ssid.strip():
            ssid = ''                                 # spaces only: not a name (but keep spaces inside one)
        password = form.get('password', '')
        saved = form.get('saved', '')
        if not ssid and saved:
            ssid = saved
        if not password and ssid in self.store.names():
            password = self.store.password_for(ssid)  # a saved network: keep its password
        if not wifi_store.valid_ssid(ssid):
            return response('200 OK', self.home('Enter a network name (1 to 32 bytes).', ssid))
        if not wifi_store.valid_password(password):
            return response('200 OK', self.home('A WiFi password is 8 to 63 characters (or empty for an open network).', ssid))
        self.log('[SETUP] Trying network %r' % ssid)   # the password is never logged
        try:
            self.joiner.start(ssid, password)
        except Exception as e:
            self.last_error = 'the radio would not start the join (%s)' % e
            return response('200 OK', self.home('Could not try that network: ' + self.last_error, ssid))
        self.join = {'ssid': ssid, 'password': password, 'result': None, 'address': '', 'done_at': None}
        return response('303 See Other', '', extra=('Location: /joining',))

    # --- progress

    def busy(self):
        return self.join is not None and (self.join['result'] is None or self.join['result'] is True)

    def tick(self):
        """Move the join along. Returns 'connected' once setup is finished."""
        join = self.join
        if join is None:
            return None
        if join['result'] is None:
            result = self.joiner.poll()
            if result is True:
                join['result'] = True
                join['address'] = self.joiner.address()
                try:
                    self.store.remember(join['ssid'], join['password'])
                except Exception as e:
                    self.log('[SETUP] Joined %r but could not save it: %s' % (join['ssid'], e))
                join['password'] = None
                join['done_at'] = self.now() + self.done_grace_s
                self.log('[SETUP] Joined %r, address %s; saved. Closing the setup network in %d s'
                         % (join['ssid'], join['address'], self.done_grace_s))
            elif result is not None:
                join['result'] = result
                join['password'] = None
                self.last_error = '%s: %s' % (join['ssid'], result)
                self.log('[SETUP] Could not join %r: %s' % (join['ssid'], result))
        if join['result'] is True and self.now() >= join['done_at']:
            return 'connected'
        return None

    # --- pages

    def home(self, error=None, ssid=''):
        if self.must_change_passcode():
            return self.passcode_page()
        names = self.store.names()
        body = '<h1>WiFi setup</h1><p class="muted">%s cannot reach any of its WiFi networks. Give it one.</p>' % escape(ssid_for(self.info.get('id', '')))
        if self.notice:
            body += ('<p class="ok">Setup passcode saved: <b>' + escape(self.notice) + '</b><br>Write it down. '
                     'This setup network asks for it from the next time it starts.</p>')
            self.notice = None
        if error:
            body += '<p class="bad">' + escape(error) + '</p>'
        elif self.join and isinstance(self.join['result'], str):
            body += '<p class="bad">Could not join ' + escape(self.join['ssid']) + ': ' + escape(self.join['result']) + '. Check the name and password and try again.</p>'
        body += '<form method="post" action="/connect">'
        if names:
            body += '<label for="saved">Saved network</label><select id="saved" name="saved"><option value="">(type a name below)</option>'
            for name in names:
                body += '<option value="' + escape(name) + '">' + escape(name) + '</option>'
            body += '</select><p class="muted">Leave the password empty to use the saved one.</p>'
        body += ('<label for="ssid">Network name</label>'
                 '<input id="ssid" name="ssid" maxlength="32" autocomplete="off" autocapitalize="none" value="' + escape(ssid) + '">'
                 '<label for="password">Password</label>'
                 '<input id="password" name="password" type="password" maxlength="64" autocomplete="off">'
                 '<button type="submit">Connect</button></form>')
        if self.level == 'open':
            body += self.status_table()
        body += '<p class="muted">Works without internet. If this page did not open by itself, go to http://%s/</p>' % self.ip
        return _page('WiFi setup', body)

    def status_table(self):
        rows = [('Board', self.info.get('id', '')), ('Firmware', self.info.get('firmware', '')),
                ('Pi', self.info.get('pi', '')), ('Saved networks', ', '.join(self.store.names()) or 'none'),
                ('Last problem', self.last_error or 'none')]
        return ('<h2 style="font-size:1.05em;margin-top:2em">Status</h2><table>'
                + ''.join('<tr><td>' + escape(k) + '</td><td>' + escape(v) + '</td></tr>' for k, v in rows)
                + '</table>')

    # Plain visible text, never type="password": a phone offers to fill a new
    # password field with a random "strong password" of its own (an iPhone did,
    # on the bench, 2026-12-09), and the board then keeps a passcode nobody
    # knows. Whoever types it has to write it down anyway.
    def passcode_page(self, error=None):
        body = ('<h1>Choose a setup passcode</h1><p>This board is still using the default setup passcode. '
                'Choose a new one (8 to 63 characters) before changing its WiFi. It protects this setup network '
                'from the next time it starts. <b>Write it down</b>: it is shown as you type, and the only way back '
                'from a forgotten one is the USB cable.</p>')
        if error:
            body += '<p class="bad">' + escape(error) + '</p>'
        body += ('<form method="post" action="/passcode">'
                 '<label for="p1">New passcode</label><input id="p1" name="passcode"' + _PLAIN + '>'
                 '<label for="p2">Again</label><input id="p2" name="again"' + _PLAIN + '>'
                 '<button type="submit">Save passcode</button></form>')
        return _page('Setup passcode', body)

    def joining(self):
        join = self.join
        if join is None:
            return self.home()
        name = escape(join['ssid'])
        if join['result'] is None:
            return _page('Connecting', '<h1>Connecting to ' + name + '</h1><p>This takes up to half a minute. '
                         'The page refreshes by itself.</p>', refresh=2)
        if join['result'] is True:
            return _page('Connected', '<h1 class="ok">Connected to ' + name + '</h1><p>The board got the address '
                         + escape(join['address']) + ' and saved this network. The setup network closes in a few '
                         'seconds and the board goes back to work. You can reconnect your phone to your usual WiFi.</p>')
        return self.home()


# --- the loop -------------------------------------------------------------------

def _is(obj, sock):
    # MicroPython's poll() returns the socket object, CPython's the fd.
    return obj is sock or (isinstance(obj, int) and obj == sock.fileno())


def _serve(client, portal):
    deadline = time.time() + CLIENT_DEADLINE_S
    raw = b''
    out = None
    try:
        client.settimeout(1)
        while True:
            try:
                req = parse_request(raw)
            except ValueError:
                out = response('400 Bad Request', _page('Bad request', '<p>That request could not be read.</p>'))
                break
            if req is not None:
                out = portal.handle(*req)
                break
            if time.time() > deadline:
                break
            try:
                chunk = client.recv(512)
            except OSError:
                chunk = None
                if time.time() > deadline:
                    break
                continue
            if not chunk:
                break
            raw += chunk
        if out:
            view = memoryview(out)
            while view:
                sent = client.send(view)
                if not sent:
                    break
                view = view[sent:]
    except Exception as e:
        portal.log('[SETUP] Dropped a request: %s' % e)
    finally:
        try:
            client.close()
        except Exception:
            pass


def run(portal, ap, ssid, passcode, feed, http_port=80, dns_port=53, timeout_s=600, log=print):
    """Run setup mode until a network has been joined ('connected') or nobody
    has used the page for `timeout_s` seconds ('timeout'). `passcode` None
    means an open setup network. The setup network is always shut down."""
    if passcode:
        ap.config(ssid=ssid, key=passcode)
    else:
        ap.config(ssid=ssid, security=0)
    ap.active(True)
    try:
        portal.ip = ap.ifconfig()[0] or AP_IP
    except Exception:
        portal.ip = AP_IP
    http = dns = None
    # Bound to the setup network's own address, not 0.0.0.0: while the board
    # joins the office WiFi from this page the setup network is still up, and
    # the page and its DNS must not answer on the office network meanwhile.
    try:
        http = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        http.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        http.bind((portal.ip, http_port))
        http.listen(2)
        dns = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        dns.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        dns.bind((portal.ip, dns_port))
        poller = select.poll()
        poller.register(http, select.POLLIN)
        poller.register(dns, select.POLLIN)
        log('[SETUP] Setup network %s is up (%s); page at http://%s/' % (ssid, 'passcode' if passcode else 'open', portal.ip))
        last_used = time.time()
        while True:
            feed()
            for item in poller.poll(200):
                obj = item[0]   # MicroPython may add elements after (obj, event)
                if _is(obj, dns):
                    try:
                        data, addr = dns.recvfrom(512)
                        answer = dns_answer(data, portal.ip)
                        if answer:
                            dns.sendto(answer, addr)
                    except OSError:
                        pass
                elif _is(obj, http):
                    try:
                        client, _ = http.accept()
                    except OSError:
                        continue
                    last_used = time.time()
                    _serve(client, portal)
            if portal.tick() == 'connected':
                return 'connected'
            if portal.busy():
                last_used = time.time()
            if time.time() - last_used > timeout_s:
                return 'timeout'
    finally:
        for s in (http, dns):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
        try:
            ap.active(False)
        except Exception:
            pass
        log('[SETUP] Setup network closed')
