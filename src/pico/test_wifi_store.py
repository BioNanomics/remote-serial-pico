import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wifi_store as W  # noqa: E402

PI = {'WIFI_SSID': 'mieweb-corp', 'WIFI_PASSWORD': 'pi-network-pw'}


class BoardDir(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()

    def saved(self):
        with open(W.FILE) as fh:
            return json.load(fh)

    def mtime_ns(self):
        return os.stat(W.FILE).st_mtime_ns


class TestLevel(unittest.TestCase):
    def test_the_default_and_anything_unknown_is_high(self):
        self.assertEqual(W.level({}), 'high')
        for junk in ('', 'HIGH', 'off', None, 3, 'secure '):
            self.assertEqual(W.level({'SECURITY': junk}), 'high', repr(junk))
        self.assertEqual(W.level({'SECURITY': 'secure'}), 'secure')
        self.assertEqual(W.level({'SECURITY': 'open'}), 'open')


class TestValidation(unittest.TestCase):
    def test_network_names_are_1_to_32_bytes_of_anything(self):
        for ok in ('a', 'My Network', 'Café Wi-Fi ☕', "o'brien & co <5G>", 'x' * 32):
            self.assertTrue(W.valid_ssid(ok), ok)
        for bad in ('', 'x' * 33, 'é' * 17, None, 5):
            self.assertFalse(W.valid_ssid(bad), repr(bad))

    def test_passwords_follow_wpa2(self):
        for ok in ('', '12345678', 'p@ss word with spaces', 'x' * 63, 'ab' * 32):
            self.assertTrue(W.valid_password(ok), ok)
        for bad in ('1234567', 'x' * 64, 'zz' * 32, 'x' * 65, None):
            self.assertFalse(W.valid_password(bad), repr(bad))


class TestStore(BoardDir):
    def test_a_board_with_nothing_saved_tries_the_pis_network(self):
        s = W.Store()
        self.assertEqual(s.candidates(PI), [('mieweb-corp', 'pi-network-pw')])
        self.assertEqual(s.names(), [])

    def test_no_network_at_all_when_config_json_still_has_its_placeholders(self):
        self.assertEqual(W.Store().candidates({'WIFI_SSID': 'your_wifi_ssid', 'WIFI_PASSWORD': 'x'}), [])
        self.assertEqual(W.Store().candidates({}), [])

    def test_the_pis_network_is_tried_as_written_whatever_its_password_looks_like(self):
        self.assertEqual(W.Store().candidates({'WIFI_SSID': 'lab', 'WIFI_PASSWORD': 'wep'}), [('lab', 'wep')])

    def test_the_network_that_last_worked_is_tried_first(self):
        s = W.Store()
        s.remember('Home', 'home-pass-1')
        s.remember('Cafe', '')
        self.assertEqual([n for n, _ in s.candidates(PI)], ['Cafe', 'Home', 'mieweb-corp'])
        s.mark_last('mieweb-corp')
        self.assertEqual([n for n, _ in W.Store().candidates(PI)], ['mieweb-corp', 'Cafe', 'Home'], 'and it survives a restart')

    def test_saving_a_known_name_replaces_it_instead_of_adding_a_duplicate(self):
        s = W.Store()
        s.remember('Home', 'old-password')
        s.remember('Other', 'other-pass')
        s.remember('Home', 'new-password')
        self.assertEqual(self.saved()['networks'], [{'ssid': 'Home', 'password': 'new-password'},
                                                    {'ssid': 'Other', 'password': 'other-pass'}])

    def test_a_saved_network_with_the_pis_name_and_password_is_not_tried_twice(self):
        s = W.Store()
        s.remember('mieweb-corp', 'pi-network-pw')
        self.assertEqual(s.candidates(PI), [('mieweb-corp', 'pi-network-pw')])

    def test_the_pis_password_is_tried_after_a_saved_one_with_the_same_name(self):
        # The office WiFi's password changed: the deployer writes the new one to
        # config.json, while the board still has the old one saved from its phone.
        s = W.Store()
        s.remember('mieweb-corp', 'older-password')
        self.assertEqual(s.candidates(PI), [('mieweb-corp', 'older-password'), ('mieweb-corp', 'pi-network-pw')])

    def test_at_most_five_networks_are_kept_newest_first(self):
        s = W.Store()
        for i in range(7):
            s.remember('net%d' % i, 'password%d' % i)
        self.assertEqual(W.Store().names(), ['net6', 'net5', 'net4', 'net3', 'net2'])

    def test_nothing_is_written_when_nothing_changed(self):
        s = W.Store()
        self.assertTrue(s.remember('Home', 'home-pass-1'))
        before = self.mtime_ns()
        self.assertFalse(s.remember('Home', 'home-pass-1'))
        self.assertFalse(s.mark_last('Home'))
        self.assertFalse(W.Store().mark_last('Home'))
        self.assertEqual(self.mtime_ns(), before, 'a board that joins the same network every boot never writes flash')

    def test_an_invalid_network_is_never_saved(self):
        s = W.Store()
        for ssid, pw in (('', 'password1'), ('x' * 33, 'password1'), ('Home', 'short')):
            with self.assertRaises(ValueError):
                s.remember(ssid, pw)
        self.assertFalse(os.path.exists(W.FILE))

    def test_a_damaged_file_means_no_saved_networks_not_a_crash(self):
        for junk in ('', 'not json', '[]', '{"networks": "Home"}', '{"networks": [5, {"ssid": ""}, {"ssid": "ok", "password": 3}]}'):
            with open(W.FILE, 'w') as fh:
                fh.write(junk)
            s = W.Store()
            self.assertEqual(s.names(), [], junk)
            self.assertEqual(s.candidates(PI), [('mieweb-corp', 'pi-network-pw')], junk)

    def test_good_entries_survive_next_to_bad_ones(self):
        with open(W.FILE, 'w') as fh:
            json.dump({'networks': [{'ssid': 'Good', 'password': 'goodpass'}, {'ssid': 'Bad', 'password': 'x'},
                                    {'ssid': 'Good', 'password': 'duplicate'}], 'last': 'Good'}, fh)
        self.assertEqual(W.Store().candidates({}), [('Good', 'goodpass')])

    def test_clear_forgets_saved_networks_and_the_passcode_but_not_the_pis_network(self):
        s = W.Store()
        s.remember('Home', 'home-pass-1')
        s.set_passcode('my-own-code')
        W.clear()
        s = W.Store()
        self.assertEqual(s.candidates(PI), [('mieweb-corp', 'pi-network-pw')])
        self.assertTrue(s.passcode_is_default())
        W.clear()   # twice is fine


class TestPasscode(BoardDir):
    def test_the_default_until_one_is_chosen(self):
        s = W.Store()
        self.assertTrue(s.passcode_is_default())
        self.assertEqual(s.passcode({}), W.DEFAULT_PASSCODE)
        self.assertEqual(s.passcode({'SETUP_PASSCODE': 'from-config-yaml'}), 'from-config-yaml')
        self.assertEqual(s.passcode({'SETUP_PASSCODE': 'short'}), W.DEFAULT_PASSCODE, 'too short for WPA2: ignored')
        s.set_passcode('chosen on the page')
        self.assertFalse(W.Store().passcode_is_default())
        self.assertEqual(W.Store().passcode({'SETUP_PASSCODE': 'from-config-yaml'}), 'chosen on the page')

    def test_a_passcode_must_be_usable_as_a_wpa2_passphrase(self):
        for bad in ('', 'short', 'x' * 64, None):
            with self.assertRaises(ValueError):
                W.Store().set_passcode(bad)


class TestSetupRequest(BoardDir):
    def test_a_request_is_used_once(self):
        self.assertFalse(W.take_setup_request())
        W.request_setup()
        self.assertTrue(W.take_setup_request())
        self.assertFalse(W.take_setup_request())


if __name__ == '__main__':
    unittest.main()
