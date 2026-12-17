"""Tests for blinds_bridge.py. The HomeKit part runs only where HAP-python is
installed; everything that decides what goes on the serial line runs anywhere."""
import os
import select
import tempfile
import time
import unittest

import blinds_bridge as bb
import rsp_config

try:
    import pyhap  # noqa: F401
    HAVE_PYHAP = True
except ImportError:
    HAVE_PYHAP = False


def read_all(fd, timeout=1.0):
    out = b''
    end = time.time() + timeout
    while time.time() < end:
        if select.select([fd], [], [], 0.05)[0]:
            out += os.read(fd, 4096)
        elif out:
            break
    return out


class Commands(unittest.TestCase):
    def test_the_command_is_the_A_form_the_flow_sent(self):
        self.assertEqual(bb.command('20', 'UP'), b'#255.20.255.A=UP\r')
        self.assertEqual(bb.command(8, 'DN'), b'#255.08.255.A=DN\r')

    def test_only_known_levels_and_real_blind_numbers(self):
        for bad in ('UPP', 'B=UP', '', 'dn'):
            with self.assertRaises(ValueError):
                bb.command('20', bad)
        for bad in ('0', '255', 'x', '20;', '-1', ''):
            with self.assertRaises(ValueError):
                bb.command(bad, 'UP')

    def test_a_home_app_position_goes_to_the_nearest_level(self):
        self.assertEqual([bb.nearest_level(p) for p in (0, 12, 13, 37, 38, 50, 62, 63, 87, 88, 100)],
                         ['DN', 'DN', 'G3', 'G3', 'G2', 'G2', 'G2', 'G1', 'G1', 'UP', 'UP'])
        self.assertEqual(bb.nearest_level(-5), 'DN')
        self.assertEqual(bb.nearest_level(140), 'UP')


class Settings(unittest.TestCase):
    CFG = ("symlinkDir: '/opt/rsp/ports'\nStateFile: '/opt/rsp/data/state.json'\n"
           "BlindsBoard: e6614103e75d242f\nBlind.Drew: '20'\nBlind.Conference East: '04'\nBlind.Eight: 8\n")

    def test_blinds_and_paths_come_from_config_yaml(self):
        s = bb.bridge_settings(rsp_config.parse_flat_yaml(self.CFG))
        self.assertEqual(s['port'], '/opt/rsp/ports/e6614103e75d242f')
        self.assertEqual(s['blinds'], [('Drew', '20'), ('Conference East', '04'), ('Eight', '08')])
        self.assertEqual(s['state_file'], '/opt/rsp/data/blinds-bridge.state')
        self.assertEqual(s['positions_file'], '/opt/rsp/data/blinds-positions.json')
        self.assertEqual((s['hap_port'], s['travel_s'], s['refresh_min']), (51826, 20, 0))

    def test_the_positions_file_sits_next_to_the_homekit_state(self):
        s = bb.bridge_settings(rsp_config.parse_flat_yaml(self.CFG + "BlindsBridgeState: '/srv/b/hap.state'\n"))
        self.assertEqual((s['state_file'], s['positions_file']), ('/srv/b/hap.state', '/srv/b/blinds-positions.json'))

    def test_mistakes_in_config_yaml_are_explained(self):
        cases = {
            "Blind.Drew: '20'\n": 'BlindsBoard',
            "BlindsBoard: b\nBlind.A: '20'\nStateFile: /s/state.json\n": 'symlinkDir',
            "BlindsBoard: b\nBlind.A: '20'\nsymlinkDir: /p\n": 'StateFile',
            "BlindsBoard: b\nsymlinkDir: /p\n": 'no blinds',
            "BlindsBoard: b\nsymlinkDir: /p\nBlind.A: '20'\nBlind.B: 20\n": 'twice',
            "BlindsBoard: b\nsymlinkDir: /p\nBlind.A: 'x'\n": '1-254',
        }
        for text, words in cases.items():
            with self.assertRaises(ValueError) as e:
                bb.bridge_settings(rsp_config.parse_flat_yaml(text))
            self.assertIn(words, str(e.exception))


class Line(unittest.TestCase):
    def test_a_command_reaches_the_other_end_of_the_port(self):
        master, slave = os.openpty()
        try:
            line = bb.SerialLine(os.ttyname(slave), gap_s=0)
            line.send(bb.command('20', 'UP'))
            self.assertEqual(read_all(master), b'#255.20.255.A=UP\r')
        finally:
            os.close(master)
            os.close(slave)

    def test_commands_are_spaced_out(self):
        master, slave = os.openpty()
        try:
            line = bb.SerialLine(os.ttyname(slave), gap_s=0.2)
            t0 = time.monotonic()
            for n in ('10', '11', '12'):
                line.send(bb.command(n, 'DN'))
            self.assertGreaterEqual(time.monotonic() - t0, 0.39)
            self.assertEqual(read_all(master).count(b'\r'), 3)
        finally:
            os.close(master)
            os.close(slave)

    def test_a_missing_board_is_an_error_not_a_silent_success(self):
        line = bb.SerialLine('/nonexistent/ports/board', gap_s=0)
        with self.assertRaises(OSError):
            line.send(bb.command('20', 'UP'))


class SavedPositions(unittest.TestCase):
    def test_positions_survive_a_restart_and_junk_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'p.json')
            p = bb.Positions(path)
            self.assertEqual(p.get('20'), 'DN')
            p.set('20', 'G2')
            self.assertEqual(bb.Positions(path).get('20'), 'G2')
            with open(path, 'w') as f:
                f.write('{"20": "SIDEWAYS", "21": "UP"}')
            q = bb.Positions(path)
            self.assertEqual((q.get('20'), q.get('21')), ('DN', 'UP'))
            with open(path, 'w') as f:
                f.write('not json')
            self.assertEqual(bb.Positions(path).get('21'), 'DN')


@unittest.skipUnless(HAVE_PYHAP, 'HAP-python not installed')
class HomeKit(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.master, self.slave = os.openpty()
        self.settings = {
            'port': os.ttyname(self.slave), 'blinds': [('Drew', '20'), ('Raj', '19')], 'hap_port': 0,
            'state_file': os.path.join(self.dir.name, 'hap.state'),
            'positions_file': os.path.join(self.dir.name, 'pos.json'), 'travel_s': 0, 'refresh_min': 0}
        self.positions = bb.Positions(self.settings['positions_file'])
        self.positions.set('19', 'UP')
        self.driver, self.blinds = bb.build_driver(
            self.settings, bb.SerialLine(self.settings['port'], gap_s=0), self.positions)

    def tearDown(self):
        os.close(self.master)
        os.close(self.slave)
        self.dir.cleanup()

    def test_one_window_covering_per_blind_starting_where_it_was_left(self):
        self.assertEqual([b.display_name for b in self.blinds], ['Drew', 'Raj'])
        self.assertEqual([b.current.get_value() for b in self.blinds], [0, 100])
        self.assertEqual([b.target.get_value() for b in self.blinds], [0, 100])

    def test_each_blind_keeps_its_homekit_id_whatever_the_order(self):
        self.assertEqual([b.aid for b in self.blinds], [120, 119])
        _, again = bb.build_driver(dict(self.settings, blinds=[('Raj', '19'), ('Drew', '20'), ('Eight', '08')]),
                                   bb.SerialLine(self.settings['port'], gap_s=0), self.positions)
        self.assertEqual({b.display_name: b.aid for b in again}, {'Raj': 119, 'Drew': 120, 'Eight': 108})

    def test_moving_a_blind_in_the_home_app_sends_its_command(self):
        drew = self.blinds[0]
        drew.target.client_update_value(60)       # what the Home app does
        self.assertEqual(read_all(self.master), b'#255.20.255.A=G2\r')
        self.assertEqual(drew.target.get_value(), 50, 'snapped to the level actually sent')
        self.assertEqual(self.positions.get('20'), 'G2')
        drew.arrival.join(1)
        self.assertEqual((drew.current.get_value(), drew.state.get_value()), (50, bb.STOPPED))

    def test_a_slider_drag_that_repeats_a_level_sends_it_once(self):
        drew = self.blinds[0]
        for value in (24, 26, 25):                # all G3
            drew.target.client_update_value(value)
        drew.target.client_update_value(0)        # a different level goes out at once
        self.assertEqual(read_all(self.master), b'#255.20.255.A=G3\r#255.20.255.A=DN\r')
        drew.last_sent = ('DN', 0.0)              # long ago: the same level is sent again
        drew.target.client_update_value(0)
        self.assertEqual(read_all(self.master), b'#255.20.255.A=DN\r')

    def test_an_unreachable_board_is_reported_not_hidden(self):
        line = bb.SerialLine('/nonexistent/ports/board', gap_s=0)
        _, blinds = bb.build_driver(dict(self.settings, port=line.path), line, self.positions)
        with self.assertRaises(OSError):
            blinds[0].move(100)
        self.assertEqual(self.positions.get('20'), 'DN', 'nothing recorded for a command never sent')


if __name__ == '__main__':
    unittest.main()
