"""Saved WiFi networks and setup-mode settings (issue #41).

config.json belongs to the Pi: the deployer rewrites it on every USB deploy
with the Pi's own WiFi, address and the board's device key. Networks someone
adds through the setup page live here instead, in wifi.json, so a redeploy
does not wipe them and the setup page can never touch the device key. An
over-the-air update never writes this file either (update.py's _NEVER).

    {"networks": [{"ssid": "...", "password": "..."}, ...],
     "last": "<ssid of the network that last worked>",
     "passcode": "<setup network passcode, once changed from the default>"}

Passwords are stored because the board needs them to join; they are never
printed, and the setup page shows network names only.

Standard library only, and MicroPython's subset of it, so the same file runs on
the board and in the desktop tests.
"""
import json
import os

FILE = 'wifi.json'
REQUEST = 'setup.req'       # present at boot: start in setup mode (see request_setup())
MAX_NETWORKS = 5
DEFAULT_PASSCODE = 'pico-setup'
PLACEHOLDER_SSID = 'your_wifi_ssid'   # what config.json holds before a deploy fills it in

# Doug's three levels for a board that cannot reach any of its networks
# (issue #41): 'high' never offers a setup network, the board just keeps
# trying; 'secure' offers one protected by a passcode; 'open' offers one with
# no password and shows the board's status on the page.
LEVELS = ('high', 'secure', 'open')


def level(config):
    """The board's security level from config.json; anything unknown is 'high'."""
    value = config.get('SECURITY', 'high')
    return value if value in LEVELS else 'high'


def valid_ssid(ssid):
    if not isinstance(ssid, str):
        return False
    n = len(ssid.encode())
    return 1 <= n <= 32


def valid_password(password):
    """WPA2: 8 to 63 characters, or a 64-digit hex key. Empty means an open network."""
    if not isinstance(password, str):
        return False
    n = len(password)
    if n == 0 or 8 <= n <= 63:
        return True
    if n == 64:
        try:
            int(password, 16)
            return True
        except ValueError:
            return False
    return False


def valid_passcode(passcode):
    """The setup network's own WPA2 passphrase: 8 to 63 characters."""
    return isinstance(passcode, str) and 8 <= len(passcode) <= 63


def _exists(path):
    try:
        os.stat(path)
        return True
    except OSError:
        return False


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


class Store:
    """wifi.json, loaded once. Every change is written straight away, and only
    if something actually changed, so a board that boots onto the same network
    every day does not write to flash every day."""

    def __init__(self, path=FILE):
        self.path = path
        self.networks = []          # [(ssid, password)], most recently added first
        self.last = None
        self.passcode_saved = None
        self._load()

    def _load(self):
        try:
            with open(self.path) as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return                  # missing or unreadable: no saved networks
        if not isinstance(data, dict):
            return
        seen = []
        for entry in data.get('networks') or []:
            if not isinstance(entry, dict):
                continue
            ssid, password = entry.get('ssid'), entry.get('password', '')
            if valid_ssid(ssid) and valid_password(password) and ssid not in seen:
                seen.append(ssid)
                self.networks.append((ssid, password))
        self.networks = self.networks[:MAX_NETWORKS]
        if valid_ssid(data.get('last')):
            self.last = data['last']
        if valid_passcode(data.get('passcode')):
            self.passcode_saved = data['passcode']

    def _snapshot(self):
        data = {'networks': [{'ssid': s, 'password': p} for s, p in self.networks]}
        if self.last:
            data['last'] = self.last
        if self.passcode_saved:
            data['passcode'] = self.passcode_saved
        return data

    def _save(self, before):
        after = self._snapshot()
        if after == before:
            return False
        tmp = self.path + '.tmp'
        with open(tmp, 'w') as fh:
            json.dump(after, fh)
        os.rename(tmp, self.path)
        return True

    # --- networks ----------------------------------------------------------

    def names(self):
        """Saved network names, for the setup page. Never the passwords."""
        return [ssid for ssid, _ in self.networks]

    def password_for(self, ssid):
        for s, p in self.networks:
            if s == ssid:
                return p
        return None

    def candidates(self, config):
        """Every network worth trying, in order: the one that last worked,
        then the other saved ones, then the Pi's network from config.json.
        The Pi's network is tried even when a network of that name is saved,
        unless with the same password: the deployer writes the new password
        when the office WiFi's changes (review of #45)."""
        out = list(self.networks)
        ssid, password = config.get('WIFI_SSID'), config.get('WIFI_PASSWORD', '')
        # Tried exactly as the deployer wrote it: only what is typed on the
        # setup page is held to WPA2's rules.
        if (valid_ssid(ssid) and ssid != PLACEHOLDER_SSID and isinstance(password, str)
                and (ssid, password) not in out):
            out.append((ssid, password))
        for i, (s, _) in enumerate(out):
            if s == self.last:
                out.insert(0, out.pop(i))
                break
        return out

    def remember(self, ssid, password):
        """A network that has just worked from the setup page: save it (an
        existing entry with the same name is replaced, not duplicated) and
        make it the one tried first."""
        if not valid_ssid(ssid) or not valid_password(password):
            raise ValueError('not a valid network name and password')
        before = self._snapshot()
        self.networks = [(ssid, password)] + [(s, p) for s, p in self.networks if s != ssid]
        self.networks = self.networks[:MAX_NETWORKS]
        self.last = ssid
        return self._save(before)

    def mark_last(self, ssid):
        """A network joined at startup: try it first next time."""
        before = self._snapshot()
        self.last = ssid
        return self._save(before)

    # --- the setup network's passcode --------------------------------------

    def passcode(self, config):
        """The setup network's passphrase: the one chosen on the setup page,
        else SETUP_PASSCODE from config.json, else the built-in default."""
        if self.passcode_saved:
            return self.passcode_saved
        configured = config.get('SETUP_PASSCODE')
        return configured if valid_passcode(configured) else DEFAULT_PASSCODE

    def passcode_is_default(self):
        """True until someone has chosen a passcode on the setup page. Like a
        router's admin/admin, the default must be changed on first use."""
        return self.passcode_saved is None

    def set_passcode(self, passcode):
        if not valid_passcode(passcode):
            raise ValueError('the passcode must be 8 to 63 characters')
        before = self._snapshot()
        self.passcode_saved = passcode
        return self._save(before)


# --- over the USB cable ------------------------------------------------------
# Both are meant to be run from a computer the board is plugged into, e.g.
#   mpremote exec "import wifi_store; wifi_store.clear()"
# and take effect at the next start. Neither is reachable over the network.

def clear(path=FILE):
    """Forget every network saved from the setup page, and the setup passcode.
    The Pi's network in config.json is untouched (redeploy to change it)."""
    _remove(path)
    _remove(path + '.tmp')


def request_setup(path=REQUEST):
    """Start in setup mode at the next start, without waiting for every network
    to fail. Ignored on a 'high' board, which never offers a setup network."""
    with open(path, 'w') as fh:
        fh.write('1')


def take_setup_request(path=REQUEST):
    """True once if request_setup() was called; the request is used up."""
    if _exists(path):
        _remove(path)
        return True
    return False
