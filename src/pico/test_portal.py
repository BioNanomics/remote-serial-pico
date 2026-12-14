import os
import random
import struct
import sys
import tempfile
import unittest
from urllib.parse import urlencode

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import portal as P  # noqa: E402
import wifi_store as W  # noqa: E402

IP = '192.168.4.1'


def req(method, path, body=b'', host=IP, extra=b''):
    head = '%s %s HTTP/1.1\r\nHost: %s\r\n' % (method, path, host)
    if body:
        head += 'Content-Type: application/x-www-form-urlencoded\r\nContent-Length: %d\r\n' % len(body)
    return head.encode() + extra + b'\r\n' + body


def status_of(raw):
    return raw.split(b'\r\n')[0].decode()


def header(raw, name):
    for line in raw.split(b'\r\n\r\n')[0].split(b'\r\n')[1:]:
        k, _, v = line.decode().partition(':')
        if k.lower() == name.lower():
            return v.strip()
    return None


def body_of(raw):
    return raw.split(b'\r\n\r\n', 1)[1].decode()


class TestParseRequest(unittest.TestCase):
    def test_a_whole_request_is_parsed(self):
        method, path, headers, body = P.parse_request(req('POST', '/connect?x=1', b'ssid=a'))
        self.assertEqual((method, path, headers['host'], body), ('POST', '/connect', IP, b'ssid=a'))

    def test_a_partial_request_asks_for_more(self):
        raw = req('POST', '/connect', b'ssid=abcdef')
        for cut in (5, len(raw) - 20, len(raw) - 1):
            self.assertIsNone(P.parse_request(raw[:cut]), cut)

    def test_absolute_urls_keep_only_the_path(self):
        self.assertEqual(P.parse_request(b'GET http://example.com/x?y HTTP/1.1\r\n\r\n')[1], '/x')
        self.assertEqual(P.parse_request(b'GET http://example.com HTTP/1.1\r\n\r\n')[1], '/')

    def test_malformed_requests_raise_value_error_only(self):
        for raw in (b'\r\n\r\n', b'GARBAGE\r\n\r\n', b'DELETE / HTTP/1.1\r\n\r\n', b'GET / FTP/1\r\n\r\n',
                    b'GET / HTTP/1.1\r\nno colon\r\n\r\n', b'GET / HTTP/1.1\r\nContent-Length: x\r\n\r\n',
                    b'POST / HTTP/1.1\r\nContent-Length: 99999\r\n\r\n', b'POST / HTTP/1.1\r\nContent-Length: -1\r\n\r\n',
                    b'GET / HTTP/1.1\r\nX: \xff\xfe\r\n\r\n', b'GET / HTTP/1.1\r\n' + b'X: y\r\n' * 400 + b'\r\n',
                    b'A' * 3000):
            with self.assertRaises(ValueError, msg=raw[:40]):
                P.parse_request(raw)

    def test_random_bytes_never_raise_anything_but_value_error(self):
        rnd = random.Random(41)
        for _ in range(2000):
            raw = bytes(rnd.randrange(256) for _ in range(rnd.randrange(80)))
            if rnd.random() < 0.5:
                raw = b'POST / HTTP/1.1\r\n' + raw + b'\r\n\r\n'
            try:
                P.parse_request(raw)
            except ValueError:
                pass


class TestForm(unittest.TestCase):
    def test_spaces_and_special_characters_survive(self):
        for value in ('My Network', 'Café ☕ 5G', "a+b&c=d%e/f?g'h\"i<j>", '   ', ''):
            body = urlencode({'ssid': value, 'password': value}).encode()
            self.assertEqual(P.parse_form(body), {'ssid': value, 'password': value}, value)

    def test_bad_escapes_and_too_many_fields_are_value_errors(self):
        for body in (b'ssid=%', b'ssid=%4', b'ssid=%zz', b'ssid=%ff%fe', b'&'.join([b'a=1'] * 20)):
            with self.assertRaises(ValueError, msg=body):
                P.parse_form(body)

    def test_escape(self):
        self.assertEqual(P.escape('<script>"x" & \'y\''), '&lt;script&gt;&quot;x&quot; &amp; &#39;y&#39;')


def dns_query(name, qtype=1, rd=True, qid=0x1234):
    q = struct.pack('>HHHHHH', qid, 0x0100 if rd else 0, 1, 0, 0, 0)
    for label in name.split('.'):
        q += bytes([len(label)]) + label.encode()
    return q + b'\x00' + struct.pack('>HH', qtype, 1)


class TestDns(unittest.TestCase):
    def test_every_name_resolves_to_the_board(self):
        for name in ('captive.apple.com', 'connectivitycheck.gstatic.com', 'www.msftconnecttest.com', 'x'):
            q = dns_query(name)
            a = P.dns_answer(q, IP)
            qid, flags, qd, an = struct.unpack('>HHHH', a[:8])
            self.assertEqual((qid, flags & 0x8000, qd, an), (0x1234, 0x8000, 1, 1), name)
            self.assertEqual(a[12:len(q)], q[12:], 'the question is echoed')
            self.assertEqual(a[-4:], bytes([192, 168, 4, 1]))

    def test_other_record_types_get_an_empty_answer(self):
        a = P.dns_answer(dns_query('captive.apple.com', qtype=28), IP)   # AAAA
        self.assertEqual(struct.unpack('>H', a[6:8])[0], 0)

    def test_garbage_is_ignored_not_fatal(self):
        q = dns_query('example.com')
        for junk in (b'', b'\x00' * 11, q[:15], q[:-2], b'\x12\x34\x81\x80' + q[4:],     # a response, not a query
                     struct.pack('>HHHHHH', 1, 0, 0, 0, 0, 0), q[:12] + b'\xc0\x0c'):
            self.assertIsNone(P.dns_answer(junk, IP), junk)
        rnd = random.Random(53)
        for _ in range(2000):
            P.dns_answer(bytes(rnd.randrange(256) for _ in range(rnd.randrange(64))), IP)


class FakeJoiner:
    def __init__(self, networks):
        self.networks = networks      # {ssid: password}
        self.pending = None
        self.polls = 0

    def start(self, ssid, password):
        self.pending = (ssid, password)
        self.polls = 0

    def poll(self):
        self.polls += 1
        if self.polls < 2:
            return None
        ssid, password = self.pending
        if ssid not in self.networks:
            return 'network not found'
        return True if self.networks[ssid] == password else 'wrong password'

    def address(self):
        return '10.3.154.168'


class PortalCase(unittest.TestCase):
    level = 'open'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.clock = [1000.0]
        self.logs = []
        self.store = W.Store()
        self.joiner = FakeJoiner({'Office': 'office-pass', 'Café ☕ 5G': "p@ss w'rd&<>"})
        self.portal = P.Portal(self.store, {}, self.level, {'id': 'e6614103e75d242f', 'firmware': '1.1.0', 'pi': '10.3.18.86:50000'},
                               self.joiner, ip=IP, now=lambda: self.clock[0], log=self.logs.append)

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()

    def send(self, raw):
        return self.portal.handle(*P.parse_request(raw))

    def get(self, path='/', host=IP):
        return self.send(req('GET', path, host=host))

    def post(self, path, fields):
        return self.send(req('POST', path, urlencode(fields).encode()))

    def finish_join(self):
        for _ in range(5):
            self.portal.tick()


class TestCaptive(PortalCase):
    def test_platform_checks_and_other_sites_are_sent_to_the_setup_page(self):
        for host, path in (('captive.apple.com', '/hotspot-detect.html'), ('connectivitycheck.gstatic.com', '/generate_204'),
                           ('www.msftconnecttest.com', '/connecttest.txt'), ('example.com', '/')):
            out = self.get(path, host=host)
            self.assertEqual(status_of(out), 'HTTP/1.1 302 Found', host)
            self.assertEqual(header(out, 'Location'), 'http://192.168.4.1/', host)

    def test_the_page_itself_and_unknown_paths(self):
        self.assertEqual(status_of(self.get('/')), 'HTTP/1.1 200 OK')
        self.assertEqual(header(self.get('/favicon.ico'), 'Location'), 'http://192.168.4.1/')
        head = self.send(req('HEAD', '/'))
        self.assertEqual(status_of(head), 'HTTP/1.1 200 OK')
        self.assertTrue(head.endswith(b'\r\n\r\n'), 'HEAD has no body')

    def test_the_page_works_offline_and_names_the_fallback_address(self):
        page = body_of(self.get('/'))
        self.assertIn('http://192.168.4.1/', page)
        self.assertNotIn('http://', page.replace('http://192.168.4.1/', ''), 'nothing is loaded from the internet')
        self.assertIn('type="password"', page)
        self.assertIn('method="post"', page)

    def test_a_bad_form_is_a_400_not_a_crash(self):
        out = self.send(req('POST', '/connect', b'ssid=%zz'))
        self.assertEqual(status_of(out), 'HTTP/1.1 400 Bad Request')


class TestConnect(PortalCase):
    def test_a_working_network_is_saved_and_setup_finishes(self):
        out = self.post('/connect', {'ssid': 'Office', 'password': 'office-pass'})
        self.assertEqual(status_of(out), 'HTTP/1.1 303 See Other')
        self.assertIn('Connecting to Office', body_of(self.get('/joining')))
        self.assertIn('refresh', body_of(self.get('/joining')))
        self.assertEqual(self.store.names(), [], 'nothing saved before it has worked')
        self.finish_join()
        self.assertEqual(W.Store().candidates({}), [('Office', 'office-pass')])
        page = body_of(self.get('/joining'))
        self.assertIn('Connected to Office', page)
        self.assertIn('10.3.154.168', page)
        self.assertIsNone(self.portal.tick(), 'the setup network stays up long enough to show that')
        self.clock[0] += P.DONE_GRACE_S
        self.assertEqual(self.portal.tick(), 'connected')

    def test_a_wrong_password_saves_nothing_keeps_what_worked_and_lets_you_retry(self):
        self.store.remember('Office', 'office-pass')
        self.post('/connect', {'ssid': 'Office', 'password': 'not-the-password'})
        self.finish_join()
        self.assertEqual(W.Store().candidates({}), [('Office', 'office-pass')], 'the working password is untouched')
        page = body_of(self.get('/joining'))
        self.assertIn('wrong password', page)
        self.assertIn('<form', page, 'and the form is right there to try again')
        self.post('/connect', {'ssid': 'Office', 'password': 'office-pass'})
        self.finish_join()
        self.clock[0] += P.DONE_GRACE_S
        self.assertEqual(self.portal.tick(), 'connected')

    def test_a_network_that_is_not_there(self):
        self.post('/connect', {'ssid': 'Nowhere', 'password': 'whatever1'})
        self.finish_join()
        self.assertIn('network not found', body_of(self.get('/')))
        self.assertEqual(self.store.names(), [])

    def test_names_and_passwords_with_spaces_and_special_characters(self):
        self.post('/connect', {'ssid': 'Café ☕ 5G', 'password': "p@ss w'rd&<>"})
        self.finish_join()
        self.assertEqual(W.Store().candidates({}), [('Café ☕ 5G', "p@ss w'rd&<>")])
        self.assertIn('Café ☕ 5G', body_of(self.get('/joining')))

    def test_a_saved_network_can_be_picked_and_keeps_its_password(self):
        self.store.remember('Office', 'office-pass')
        page = body_of(self.get('/'))
        self.assertIn('<option value="Office">', page)
        self.post('/connect', {'saved': 'Office', 'ssid': '', 'password': ''})
        self.assertEqual(self.joiner.pending, ('Office', 'office-pass'))

    def test_bad_input_is_explained_not_tried(self):
        for fields, words in (({'ssid': '', 'password': 'whatever1'}, 'network name'),
                              ({'ssid': '   ', 'password': 'whatever1'}, 'network name'),
                              ({'ssid': 'x' * 33, 'password': 'whatever1'}, 'network name'),
                              ({'ssid': 'Office', 'password': 'short'}, '8 to 63')):
            out = self.post('/connect', fields)
            self.assertIn(words, body_of(out), fields)
            self.assertIsNone(self.joiner.pending, fields)

    def test_one_join_at_a_time(self):
        self.post('/connect', {'ssid': 'Office', 'password': 'office-pass'})
        out = self.post('/connect', {'ssid': 'Other', 'password': 'other-pass'})
        self.assertEqual(header(out, 'Location'), '/joining')
        self.assertEqual(self.joiner.pending[0], 'Office')

    def test_passwords_never_reach_a_page_a_url_or_the_log(self):
        self.store.remember('Saved', 'saved-secret')
        self.post('/connect', {'ssid': 'Office', 'password': 'wrong-secret'})
        self.finish_join()
        self.post('/connect', {'ssid': 'Office', 'password': 'office-pass'})
        pages = [self.get('/'), self.get('/joining')]
        self.finish_join()
        pages += [self.get('/'), self.get('/joining')]
        everything = b''.join(pages).decode() + '\n'.join(self.logs)
        for secret in ('saved-secret', 'wrong-secret', 'office-pass'):
            self.assertNotIn(secret, everything)
        self.assertNotIn('?', ''.join(h for p in pages for h in [header(p, 'Location') or '']))


class TestOpenStatus(PortalCase):
    def test_an_open_board_shows_its_status_but_no_passwords(self):
        self.store.remember('Home', 'home-pass-1')
        page = body_of(self.get('/'))
        for text in ('e6614103e75d242f', '1.1.0', '10.3.18.86:50000', 'Home'):
            self.assertIn(text, page)
        self.assertNotIn('home-pass-1', page)


class TestSecure(PortalCase):
    level = 'secure'

    def test_the_default_passcode_must_be_changed_before_anything_else(self):
        page = body_of(self.get('/'))
        self.assertIn('Choose a setup passcode', page)
        self.assertNotIn('e6614103e75d242f', page, 'no status on a secure board')
        self.post('/connect', {'ssid': 'Office', 'password': 'office-pass'})
        self.assertIsNone(self.joiner.pending, 'no join until the passcode is changed')

        self.assertIn('different', body_of(self.post('/passcode', {'passcode': 'new-code-1', 'again': 'new-code-2'})))
        self.assertIn('8 to 63', body_of(self.post('/passcode', {'passcode': 'short', 'again': 'short'})))
        self.assertIn('other than the default', body_of(self.post('/passcode', {'passcode': W.DEFAULT_PASSCODE,
                                                                                'again': W.DEFAULT_PASSCODE})))
        self.assertTrue(self.store.passcode_is_default())

        out = self.post('/passcode', {'passcode': 'our own code', 'again': 'our own code'})
        self.assertEqual(header(out, 'Location'), '/')
        self.assertEqual(W.Store().passcode({}), 'our own code')
        self.assertNotIn('our own code', '\n'.join(self.logs))
        self.assertIn('Network name', body_of(self.get('/')))
        self.post('/connect', {'ssid': 'Office', 'password': 'office-pass'})
        self.assertEqual(self.joiner.pending, ('Office', 'office-pass'))

    def test_the_passcode_is_typed_in_plain_text_no_phone_will_fill_in(self):
        # An iPhone filled a type="password" autocomplete="new-password" field with a
        # random "strong password", and the board kept a passcode nobody knew.
        page = body_of(self.get('/'))
        self.assertNotIn('type="password"', page)
        self.assertNotIn('new-password', page)
        self.assertEqual(page.count('type="text"'), 2)
        self.assertEqual(page.count('autocomplete="off"'), 2)
        self.assertEqual(page.count('autocapitalize="none"'), 2)
        self.assertIn('Write it down', page)

    def test_the_chosen_passcode_is_shown_back_once_so_it_can_be_written_down(self):
        self.post('/passcode', {'passcode': 'our <own> code', 'again': 'our <own> code'})
        page = body_of(self.get('/'))
        self.assertIn('Setup passcode saved: <b>our &lt;own&gt; code</b>', page)
        self.assertNotIn('our &lt;own&gt; code', body_of(self.get('/')), 'only once')

    def test_a_chosen_passcode_cannot_be_replaced_from_the_page(self):
        self.post('/passcode', {'passcode': 'our own code', 'again': 'our own code'})
        out = self.post('/passcode', {'passcode': 'someone else', 'again': 'someone else'})
        self.assertEqual(header(out, 'Location'), '/')
        self.assertEqual(W.Store().passcode({}), 'our own code')

    def test_an_open_board_has_no_passcode_page(self):
        self.portal.level = 'open'
        self.assertNotIn('Choose a setup passcode', body_of(self.get('/')))
        self.post('/passcode', {'passcode': 'our own code', 'again': 'our own code'})
        self.assertTrue(self.store.passcode_is_default())


class FakeWlan:
    def __init__(self, status):
        self._status = status
        self.disconnects = 0

    def disconnect(self):
        self.disconnects += 1

    def active(self, on=None):
        return True

    def connect(self, ssid, password):
        pass

    def isconnected(self):
        return self._status == 3

    def status(self):
        return self._status


class TestStationJoin(unittest.TestCase):
    def join(self, status, clock=lambda: 0):
        wlan = FakeWlan(status)
        j = P.StationJoin(wlan, timeout_s=20, now=clock)
        j.start('mieweb-corp', 'whatever1')
        wlan.disconnects = 0          # start() clears any earlier attempt
        return wlan, j

    def test_a_failed_join_stops_the_radio_retrying(self):
        # On the bench the chip kept retrying a wrong password in the background,
        # and phones could no longer join the setup network reliably.
        for status, reason in ((-3, 'wrong password'), (-2, 'network not found'), (-1, 'could not connect'), (-7, 'join failed (status -7)')):
            wlan, j = self.join(status)
            self.assertEqual(j.poll(), reason)
            self.assertEqual(wlan.disconnects, 1, reason)

    def test_a_join_with_no_answer_also_stops(self):
        t = [0]
        wlan, j = self.join(1, clock=lambda: t[0])
        self.assertIsNone(j.poll())
        t[0] = 21
        self.assertEqual(j.poll(), 'no answer from the network')
        self.assertEqual(wlan.disconnects, 1)

    def test_a_join_in_progress_or_done_is_left_alone(self):
        for status, result in ((1, None), (3, True)):
            wlan, j = self.join(status)
            self.assertEqual(j.poll(), result)
            self.assertEqual(wlan.disconnects, 0)


class TestNames(unittest.TestCase):
    def test_the_setup_network_name_is_stable_and_short(self):
        self.assertEqual(P.ssid_for('e6614103e75d242f'), 'Pico-Setup-5d242f')
        self.assertTrue(W.valid_ssid(P.ssid_for('e6614103e75d242f')))


if __name__ == '__main__':
    unittest.main()
