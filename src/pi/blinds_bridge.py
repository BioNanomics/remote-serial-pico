"""HomeKit bridge for MechoNet blinds, so the Apple Home app drives them
without Node-RED.

One process on the Pi presents itself to the Home app as a bridge with one
window covering per blind. When someone moves a blind in the Home app, the
bridge writes a MechoNet command into the board's port under symlinkDir,
exactly as any other program would; PtyServer carries it to the Pico and the
Pico to the blinds controller (MNI card).

Commands are the "A" form Raj's Node-RED flow always sent:

    #255.<blind>.255.A=<level>\r      level: DN, G3, G2, G1, UP

On the bench (2026-12-17) a blind that had been sent an "A" command ignored
"B" commands afterwards, so the bridge sends only "A" commands. The MNI card
sent no reply to either form, so the bridge cannot read a blind's position:
like the Node-RED flow, it reports a blind at the level it was last sent,
once the blind has had time to get there.

Configuration lives in config.yaml (flat `key: value`, read by rsp_config):

    BlindsBoard: e6614103e75d242f       # board name or serial under symlinkDir
    Blind.Drew: '20'                    # one line per blind: Home app name: number
    BlindsBridgePort: 51826             # optional
    BlindsBridgeState: '<root>/data/blinds-bridge.state'   # optional
    BlindsTravelSeconds: 20             # optional, time a blind takes to move
    BlindsRefreshMinutes: 0             # optional, resend each blind's level

Run:  python blinds_bridge.py --config <root>/config.yaml
The first start prints the setup code to type into the Home app.
"""
import json
import logging
import os
import signal
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rsp_config  # noqa: E402

log = logging.getLogger('blinds_bridge')

# Home app position (0 = closed/down, 100 = open/up) of each MechoNet level,
# as in the Node-RED flow's mapPercent.
LEVELS = (('DN', 0), ('G3', 25), ('G2', 50), ('G1', 75), ('UP', 100))
LEVEL_POSITION = dict(LEVELS)

# HomeKit PositionState values.
CLOSING, OPENING, STOPPED = 0, 1, 2

# Gap between two commands on the serial line, so a scene that moves every
# blind at once does not run them together on the MNI card.
COMMAND_GAP_S = 0.3

# Dragging a blind's slider in the Home app can send the same position several
# times in a row; the same level to the same blind within this window is sent once.
REPEAT_WINDOW_S = 5.0

# HomeKit accessory id of blind N is AID_BASE + N (ids 1 and 7 are reserved).
AID_BASE = 100


def nearest_level(position):
    """The MechoNet level closest to a Home app position (0-100)."""
    position = max(0, min(100, int(position)))
    return min(LEVELS, key=lambda lv: (abs(lv[1] - position), -lv[1]))[0]


def blind_number(value):
    """Normalize a blind number to the two digits the MNI card is sent."""
    text = str(value).strip()
    if not text.isdigit() or not 1 <= int(text) <= 254:
        raise ValueError(f'blind number must be 1-254, got {value!r}')
    return f'{int(text):02d}'


def command(number, level):
    """The MechoNet command that moves one blind to a level."""
    if level not in LEVEL_POSITION:
        raise ValueError(f'unknown level {level!r}')
    return f'#255.{blind_number(number)}.255.A={level}\r'.encode('ascii')


def bridge_settings(cfg):
    """Pull the bridge's settings out of a parsed config.yaml.

    Raises ValueError with a message meant for the person editing the file.
    """
    board = cfg.get('BlindsBoard')
    if not board:
        raise ValueError('config.yaml has no BlindsBoard: (the board name or serial the blinds hang off)')
    symlink_dir = cfg.get('symlinkDir')
    if not symlink_dir:
        raise ValueError('config.yaml has no symlinkDir: (where PtyServer puts the boards\' ports)')
    blinds = []
    seen = set()
    for key, value in cfg.items():
        if not key.startswith('Blind.'):
            continue
        name = key[len('Blind.'):].strip()
        if not name:
            raise ValueError(f'{key}: needs a name after "Blind."')
        number = blind_number(value)
        if number in seen:
            raise ValueError(f'{key}: blind {number} is listed twice')
        seen.add(number)
        blinds.append((name, number))
    if not blinds:
        raise ValueError("config.yaml lists no blinds: add lines like  Blind.Drew: '20'")
    state_file = cfg.get('BlindsBridgeState')
    if not state_file:
        if not cfg.get('StateFile'):
            raise ValueError('config.yaml has neither BlindsBridgeState: nor StateFile: to place the bridge\'s state next to')
        state_file = os.path.join(os.path.dirname(str(cfg['StateFile'])), 'blinds-bridge.state')
    state_file = str(state_file)
    return {
        'port': os.path.join(str(symlink_dir), str(board)),
        'blinds': blinds,
        'hap_port': int(cfg.get('BlindsBridgePort', 51826)),
        'state_file': state_file,
        'positions_file': os.path.join(os.path.dirname(state_file), 'blinds-positions.json'),
        'travel_s': max(0, int(cfg.get('BlindsTravelSeconds', 20))),
        'refresh_min': max(0, int(cfg.get('BlindsRefreshMinutes', 0))),
    }


class SerialLine:
    """Writes commands into the board's port, one at a time.

    The port is opened for each command: the symlink follows the board to a new
    pty whenever PtyServer restarts, and nothing here reads from it.
    """

    def __init__(self, path, gap_s=COMMAND_GAP_S, opener=None):
        self.path = path
        self.gap_s = gap_s
        self.lock = threading.Lock()
        self.last = 0.0
        self.opener = opener or (lambda p: os.open(p, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK))

    def send(self, data):
        with self.lock:
            wait = self.last + self.gap_s - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            fd = self.opener(self.path)   # OSError when the board is not connected
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
            self.last = time.monotonic()


class Positions:
    """The level each blind was last sent, kept across restarts."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        try:
            with open(path) as f:
                self.levels = {k: v for k, v in json.load(f).items() if v in LEVEL_POSITION}
        except (OSError, ValueError):
            self.levels = {}

    def get(self, number, default='DN'):
        return self.levels.get(number, default)

    def set(self, number, level):
        with self.lock:
            self.levels[number] = level
            tmp = self.path + '.tmp'
            try:
                with open(tmp, 'w') as f:
                    json.dump(self.levels, f)
                os.replace(tmp, self.path)
            except OSError as e:
                log.warning('could not save blind positions to %s: %s', self.path, e)


def build_driver(settings, line, positions):
    """Make the HAP-python driver with one bridge and a window covering per blind."""
    from pyhap.accessory import Accessory, Bridge
    from pyhap.accessory_driver import AccessoryDriver
    from pyhap.const import CATEGORY_WINDOW_COVERING

    class Blind(Accessory):
        category = CATEGORY_WINDOW_COVERING

        def __init__(self, driver, name, number):
            # The accessory id follows the blind number, so the Home app keeps
            # each blind's room and settings when the list in config.yaml is
            # reordered or grows.
            super().__init__(driver, name, aid=AID_BASE + int(number))
            self.number = number
            self.arrival = None
            self.last_sent = (None, 0.0)   # (level, time.monotonic())
            position = LEVEL_POSITION[positions.get(number)]
            self.set_info_service(manufacturer='MechoShade (MechoNet)', model='MNI blind',
                                  serial_number=f'blind-{number}')
            svc = self.add_preload_service('WindowCovering')
            self.current = svc.configure_char('CurrentPosition')
            self.target = svc.configure_char('TargetPosition', setter_callback=self.move)
            self.state = svc.configure_char('PositionState')
            # configure_char skips a value of 0, so set them here.
            self.current.set_value(position, should_notify=False)
            self.target.set_value(position, should_notify=False)
            self.state.set_value(STOPPED, should_notify=False)

        def move(self, value):
            level = nearest_level(value)
            position = LEVEL_POSITION[level]
            last_level, last_time = self.last_sent
            if level == last_level and time.monotonic() - last_time < REPEAT_WINDOW_S:
                if position != value:
                    self.target.set_value(position)
                return
            try:
                line.send(command(self.number, level))
            except OSError as e:
                log.error('blind %s (%s): could not reach the board at %s: %s', self.display_name,
                          self.number, line.path, e)
                raise   # the Home app shows the blind as not responding
            self.last_sent = (level, time.monotonic())
            log.info('blind %s (%s) -> %s', self.display_name, self.number, level)
            positions.set(self.number, level)
            if position != value:
                self.target.set_value(position)
            now = self.current.get_value()
            self.state.set_value(STOPPED if now == position else (OPENING if position > now else CLOSING))
            if self.arrival:
                self.arrival.cancel()
            self.arrival = threading.Timer(settings['travel_s'], self.arrived, args=(position,))
            self.arrival.daemon = True
            self.arrival.start()

        def arrived(self, position):
            self.current.set_value(position)
            self.state.set_value(STOPPED)

    driver = AccessoryDriver(port=settings['hap_port'], persist_file=settings['state_file'])
    bridge = Bridge(driver, 'Blinds')
    bridge.set_info_service(manufacturer='remote-serial-pico', model='Blinds bridge')
    blinds = []
    for name, number in settings['blinds']:
        blind = Blind(driver, name, number)
        bridge.add_accessory(blind)
        blinds.append(blind)
    driver.add_accessory(bridge)
    return driver, blinds


def refresh_loop(settings, line, positions, stop):
    """Resend each blind's level every BlindsRefreshMinutes (0: never).

    For the case Mecho support described (blinds rolling up on their own when
    "A" commands are not repeated); off unless config.yaml turns it on.
    """
    period = settings['refresh_min'] * 60
    while period and not stop.wait(period):
        for _, number in settings['blinds']:
            try:
                line.send(command(number, positions.get(number)))
            except OSError as e:
                log.warning('refresh of blind %s skipped: %s', number, e)


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s: %(message)s')
    config_path, _ = rsp_config.split_config_arg(list(sys.argv[1:] if argv is None else argv))
    try:
        settings = bridge_settings(rsp_config.load(config_path))
    except (OSError, ValueError) as e:
        log.error('%s', e)
        return 2
    line = SerialLine(settings['port'])
    positions = Positions(settings['positions_file'])
    driver, _ = build_driver(settings, line, positions)
    log.info('bridge for %d blind(s) on %s, HomeKit port %d', len(settings['blinds']),
             settings['port'], settings['hap_port'])
    if not driver.state.paired:
        log.info('not paired yet: in the Home app, Add Accessory -> More options -> Blinds, '
                 'setup code %s', driver.state.pincode.decode())
    stop = threading.Event()
    threading.Thread(target=refresh_loop, args=(settings, line, positions, stop), daemon=True).start()
    signal.signal(signal.SIGTERM, driver.signal_handler)
    driver.start()
    stop.set()
    return 0


if __name__ == '__main__':
    sys.exit(main())
