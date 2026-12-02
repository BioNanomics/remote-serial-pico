"""Run with:  python3 -m unittest discover -s src/pi -p 'test_*.py'"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import PicoScriptDeployer as D  # noqa: E402


def fake_run(table):
    """A stand-in for run(): maps a command tuple to its output (None = missing/failing)."""
    def run(cmd):
        return table.get(tuple(cmd))
    return run


class TestNmcli(unittest.TestCase):

    def test_reads_active_wifi_connection_whatever_it_is_called(self):
        run = fake_run({
            ('nmcli', '-t', '-f', 'NAME,TYPE', 'connection', 'show', '--active'):
                'Wired connection 1:802-3-ethernet\ncloud-init mieweb-corp:802-11-wireless',
            ('nmcli', '-g', '802-11-wireless.ssid', 'connection', 'show', 'cloud-init mieweb-corp'): 'mieweb-corp',
            ('nmcli', '-s', '-g', '802-11-wireless-security.psk', 'connection', 'show', 'cloud-init mieweb-corp'): 'secret',
        })
        self.assertEqual(D.wifi_credentials_from_nmcli(run), ('mieweb-corp', 'secret'))

    def test_no_nmcli_means_none(self):
        self.assertEqual(D.wifi_credentials_from_nmcli(fake_run({})), (None, None))

    def test_unescapes_colons_in_names(self):
        run = fake_run({
            ('nmcli', '-t', '-f', 'NAME,TYPE', 'connection', 'show', '--active'): 'office\\:5G:802-11-wireless',
            ('nmcli', '-g', '802-11-wireless.ssid', 'connection', 'show', 'office:5G'): 'office\\:5G',
            ('nmcli', '-s', '-g', '802-11-wireless-security.psk', 'connection', 'show', 'office:5G'): 'p',
        })
        self.assertEqual(D.wifi_credentials_from_nmcli(run), ('office:5G', 'p'))


class TestKeyfileFallback(unittest.TestCase):

    def test_finds_psk_by_ssid_line_not_filename(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, 'preconfigured.nmconnection'), 'w') as fh:
                fh.write('[wifi]\nssid=mieweb-corp\n[wifi-security]\npsk=abc\n')
            run = fake_run({('iwgetid', '-r'): 'mieweb-corp'})
            self.assertEqual(D.wifi_credentials_from_files(run, keyfile_dir=d), ('mieweb-corp', 'abc'))

    def test_ignores_keyfile_for_a_different_network(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, 'home.nmconnection'), 'w') as fh:
                fh.write('[wifi]\nssid=home\n[wifi-security]\npsk=zzz\n')
            run = fake_run({('iwgetid', '-r'): 'mieweb-corp'})
            self.assertEqual(D.wifi_credentials_from_files(run, keyfile_dir=d), ('mieweb-corp', None))


class TestHostapdFallback(unittest.TestCase):

    def _conf(self, d, text):
        path = os.path.join(d, 'hostapd.conf')
        with open(path, 'w') as fh:
            fh.write(text)
        return path

    def test_reads_ssid_and_passphrase_ignoring_comments_and_blanks(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._conf(d, '# the Picos\' own network\ninterface=wlan0\n\nssid=PicoNet\n'
                                 'wpa=2\nwpa_passphrase=pico-secret\n#ssid=commented-out\n')
            self.assertEqual(D.wifi_credentials_from_hostapd(path), ('PicoNet', 'pico-secret'))

    def test_missing_file_means_none(self):
        self.assertEqual(D.wifi_credentials_from_hostapd('/nonexistent/hostapd.conf'), (None, None))

    def test_open_network_has_no_passphrase(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._conf(d, 'ssid=OpenNet\n')
            self.assertEqual(D.wifi_credentials_from_hostapd(path), ('OpenNet', None))

    def test_hostapd_is_used_only_when_nmcli_and_keyfiles_know_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._conf(d, 'ssid=PicoNet\nwpa_passphrase=pico-secret\n')
            with mock.patch.object(D, 'NM_KEYFILE_DIR', d):
                # AP-mode interface: nmcli lists no wireless connection, iwgetid sees nothing
                self.assertEqual(D.get_wifi_credentials(fake_run({}), hostapd_conf=path),
                                 ('PicoNet', 'pico-secret', 'hostapd'))
                # but a real client connection still wins
                run = fake_run({
                    ('nmcli', '-t', '-f', 'NAME,TYPE', 'connection', 'show', '--active'): 'x:802-11-wireless',
                    ('nmcli', '-g', '802-11-wireless.ssid', 'connection', 'show', 'x'): 'mieweb-corp',
                    ('nmcli', '-s', '-g', '802-11-wireless-security.psk', 'connection', 'show', 'x'): 'secret',
                })
                self.assertEqual(D.get_wifi_credentials(run, hostapd_conf=path), ('mieweb-corp', 'secret', 'nmcli'))


class TestIpAddress(unittest.TestCase):

    IP_WLAN0 = ('ip', '-4', '-o', 'addr', 'show', 'dev', 'wlan0')

    def test_prefers_the_wifi_interface_over_the_default_route(self):
        run = fake_run({self.IP_WLAN0: '3: wlan0    inet 10.42.0.1/24 brd 10.42.0.255 scope global noprefixroute wlan0\\       valid_lft forever preferred_lft forever'})
        with mock.patch.object(D, 'ip_address_with_default_route', lambda: '10.3.177.167'):
            self.assertEqual(D.get_ip_address(run), '10.42.0.1')

    def test_falls_back_to_the_default_route_when_wifi_has_no_address(self):
        for output in (None, '', '3: wlan0    <BROADCAST,MULTICAST> mtu 1500'):
            run = fake_run({self.IP_WLAN0: output})
            with mock.patch.object(D, 'ip_address_with_default_route', lambda: '10.3.177.167'):
                self.assertEqual(D.get_ip_address(run), '10.3.177.167', repr(output))

    def test_none_when_nothing_has_an_address_yet(self):
        with mock.patch.object(D, 'ip_address_with_default_route', lambda: None):
            self.assertIsNone(D.get_ip_address(fake_run({})))


class TestWaitForNetwork(unittest.TestCase):

    def test_returns_as_soon_as_everything_is_known(self):
        calls = []
        table = {
            ('nmcli', '-t', '-f', 'NAME,TYPE', 'connection', 'show', '--active'): 'x:802-11-wireless',
            ('nmcli', '-g', '802-11-wireless.ssid', 'connection', 'show', 'x'): 'ssid',
            ('nmcli', '-s', '-g', '802-11-wireless-security.psk', 'connection', 'show', 'x'): 'psk',
        }
        with mock.patch.object(D, 'get_ip_address', lambda: '10.0.0.5'):
            out = D.wait_for_network(fake_run(table), timeout=30, sleep=calls.append)
        self.assertEqual(out, ('ssid', 'psk', 'nmcli', '10.0.0.5'))
        self.assertEqual(calls, [], 'must not sleep when nothing is missing')

    def test_waits_for_the_network_then_succeeds(self):
        ips = iter([None, None, '10.0.0.5'])
        table = {
            ('nmcli', '-t', '-f', 'NAME,TYPE', 'connection', 'show', '--active'): 'x:802-11-wireless',
            ('nmcli', '-g', '802-11-wireless.ssid', 'connection', 'show', 'x'): 'ssid',
            ('nmcli', '-s', '-g', '802-11-wireless-security.psk', 'connection', 'show', 'x'): 'psk',
        }
        slept = []
        with mock.patch.object(D, 'get_ip_address', lambda: next(ips)):
            out = D.wait_for_network(fake_run(table), timeout=30, sleep=slept.append)
        self.assertEqual(out[3], '10.0.0.5')
        self.assertEqual(slept, [2, 2])

    def test_gives_up_after_timeout(self):
        clock = iter([0, 0, 100])
        with mock.patch.object(D.time, 'monotonic', lambda: next(clock)), \
             mock.patch.object(D, 'get_ip_address', lambda: None):
            out = D.wait_for_network(fake_run({}), timeout=30, sleep=lambda s: None)
        self.assertEqual(out, (None, None, 'keyfile', None))


class TestConfigAndTransfer(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = os.path.join(self.tmp.name, 'deployer.log')
        self.cfg = os.path.join(self.tmp.name, 'config.json')
        self.patches = [mock.patch.object(D, 'LOG_PATH', self.log),
                        mock.patch.object(D, 'get_ip_address', lambda: '10.3.18.86')]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _log(self):
        return open(self.log).read() if os.path.exists(self.log) else ''

    def test_config_gets_wifi_ip_and_serial(self):
        run = fake_run({
            ('nmcli', '-t', '-f', 'NAME,TYPE', 'connection', 'show', '--active'): 'x:802-11-wireless',
            ('nmcli', '-g', '802-11-wireless.ssid', 'connection', 'show', 'x'): 'mieweb-corp',
            ('nmcli', '-s', '-g', '802-11-wireless-security.psk', 'connection', 'show', 'x'): 'secret',
        })
        self.assertTrue(D.update_config_json('e661abcd', path=self.cfg, run=run, timeout=0))
        c = json.load(open(self.cfg))
        self.assertEqual((c['WIFI_SSID'], c['WIFI_PASSWORD'], c['IP_ADDRESS'], c['PORT'], c['PICO_ID']),
                         ('mieweb-corp', 'secret', '10.3.18.86', 50000, 'e661abcd'))
        self.assertIn('via nmcli', self._log())

    def test_unknown_credentials_keep_existing_values_and_warn(self):
        with open(self.cfg, 'w') as fh:
            json.dump({'WIFI_SSID': 'hand-edited', 'WIFI_PASSWORD': 'kept', 'IP_ADDRESS': 'x', 'PORT': 1, 'PICO_ID': '1'}, fh)
        self.assertFalse(D.update_config_json('e661abcd', path=self.cfg, run=fake_run({}), timeout=0))
        c = json.load(open(self.cfg))
        self.assertEqual((c['WIFI_SSID'], c['WIFI_PASSWORD']), ('hand-edited', 'kept'))
        self.assertIn('WARNING', self._log())

    def test_transfer_reports_failure_honestly(self):
        with mock.patch.object(D.subprocess, 'check_call', side_effect=D.subprocess.CalledProcessError(1, 'rshell')):
            self.assertFalse(D.transfer_script_to_pico('/dev/ttyACM0'))
        self.assertIn('NOT deployed', self._log())
        self.assertNotIn('deployed :)', self._log())

    def test_reset_is_a_hard_reset_not_ctrl_d(self):
        writes = []
        with mock.patch.object(D.os, 'open', lambda *a, **k: 7), \
             mock.patch.object(D.os, 'write', lambda fd, b: writes.append((fd, b))), \
             mock.patch.object(D.os, 'close', lambda fd: None), \
             mock.patch.object(D.time, 'sleep', lambda s: None), \
             mock.patch.object(D.tty, 'setraw', lambda fd: None):
            self.assertTrue(D.reset_pico('/dev/ttyACM0'))
        sent = b''.join(b for _, b in writes)
        self.assertNotIn(b'\x04', sent)   # a soft reset left the radio unusable
        self.assertTrue(sent.startswith(b'\r\x03\x03'))
        self.assertIn(b'machine.reset()', sent)
        self.assertIn('hard reset', self._log())

    def test_reset_failure_is_logged_not_raised(self):
        with mock.patch.object(D.os, 'open', side_effect=OSError(2, 'gone')):
            self.assertFalse(D.reset_pico('/dev/ttyACM0'))
        self.assertIn('could not open', self._log())

    def test_transfer_reports_success(self):
        with mock.patch.object(D.subprocess, 'check_call', return_value=0):
            self.assertTrue(D.transfer_script_to_pico('/dev/ttyACM0'))
        self.assertIn('deployed :)', self._log())


class TestDeployStateLocation(unittest.TestCase):
    """The records are root's state; they must not live in anyone's home
    directory (PR #37 review)."""

    def test_default_is_under_var_lib_and_shared_with_the_flasher(self):
        import importlib
        import PicoFirmwareFlasher as F
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('PICO_DEPLOY_STATE_DIR', None)
            d = importlib.reload(D).DEPLOY_STATE_DIR
            f = importlib.reload(F).DEPLOY_STATE_DIR
        self.assertEqual(d, '/var/lib/remote-serial-pico/deployed')
        self.assertEqual(f, d, 'the flasher must clear the records the deployer writes')
        self.assertFalse(d.startswith('/home'))


class TestSkipUnchangedDeploy(unittest.TestCase):
    """A watchdog reset, main.py's own machine.reset() and every Pi boot
    re-enumerate the board; none of them may redeploy and reset it again."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.state = os.path.join(d, 'deployed')
        self.files = {}
        for name in ('main.py', 'net_util.py', 'frame.py', 'config.json'):
            path = os.path.join(d, name)
            with open(path, 'w') as fh:
                fh.write(f'# {name}\n')
            self.files[name] = path
        self.calls = []
        self.patches = [
            mock.patch.object(D, 'LOG_PATH', os.path.join(d, 'deployer.log')),
            mock.patch.object(D, 'DEPLOY_STATE_DIR', self.state),
            mock.patch.object(D, 'PICO_MAIN_PATH', self.files['main.py']),
            mock.patch.object(D, 'PICO_NET_UTIL_PATH', self.files['net_util.py']),
            mock.patch.object(D, 'PICO_FRAME_PATH', self.files['frame.py']),
            mock.patch.object(D, 'PICO_CONFIG_PATH', self.files['config.json']),
            mock.patch.object(D, 'update_config_json', lambda serial: True),
            mock.patch.object(D, 'transfer_script_to_pico',
                              lambda port: self.calls.append('copy') or self.copy_ok),
            mock.patch.object(D, 'reset_pico',
                              lambda port: self.calls.append('reset') or self.reset_ok),
            mock.patch.object(D.sys, 'argv', ['x', '/dev/ttyACM0', '2e8a', '0005', 'e661abcd']),
        ]
        self.copy_ok = self.reset_ok = True
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _log(self):
        return open(os.path.join(self.tmp.name, 'deployer.log')).read()

    def test_first_plug_in_copies_and_resets(self):
        self.assertEqual(D.main(), 0)
        self.assertEqual(self.calls, ['copy', 'reset'])

    def test_re_enumeration_with_nothing_changed_leaves_the_board_alone(self):
        D.main()
        self.calls.clear()
        self.assertEqual(D.main(), 0)
        self.assertEqual(self.calls, [])
        self.assertIn('leaving it alone', self._log())

    def test_new_wifi_or_address_in_config_redeploys(self):
        D.main()
        self.calls.clear()
        with open(self.files['config.json'], 'w') as fh:
            fh.write('{"WIFI_SSID": "other"}')
        D.main()
        self.assertEqual(self.calls, ['copy', 'reset'])

    def test_new_firmware_redeploys(self):
        D.main()
        self.calls.clear()
        with open(self.files['main.py'], 'a') as fh:
            fh.write('# changed\n')
        D.main()
        self.assertEqual(self.calls, ['copy', 'reset'])

    def test_failed_copy_is_retried_on_the_next_plug_in(self):
        self.copy_ok = False
        self.assertEqual(D.main(), 1)
        self.copy_ok = True
        self.calls.clear()
        D.main()
        self.assertEqual(self.calls, ['copy', 'reset'])

    def test_failed_reset_is_retried_on_the_next_plug_in(self):
        # The board is left at the REPL; a replug must not be skipped.
        self.reset_ok = False
        D.main()
        self.reset_ok = True
        self.calls.clear()
        D.main()
        self.assertEqual(self.calls, ['copy', 'reset'])

    def test_records_are_per_board(self):
        D.main()
        self.calls.clear()
        with mock.patch.object(D.sys, 'argv', ['x', '/dev/ttyACM1', '2e8a', '0005', 'e661beef']):
            D.main()
        self.assertEqual(self.calls, ['copy', 'reset'])

    def test_serial_cannot_escape_the_state_directory(self):
        D.remember_deployed('../../etc/passwd', 'abc', state_dir=self.state)
        self.assertEqual(os.listdir(self.state), ['etcpasswd'])


if __name__ == '__main__':
    unittest.main()
