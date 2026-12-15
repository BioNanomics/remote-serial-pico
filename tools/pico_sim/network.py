"""Stand-in for MicroPython's `network` module.

Joins instantly, unless PICO_SIM_WIFI_FAILS=N is set, in which case the first
N connect() calls raise OSError EPERM, the way a freshly flashed Pico W's radio
does on its first boot (seen on two boards, 2026-09-11).

PICO_SIM_NETWORKS='{"Office": "secret123", "Cafe": ""}' says which networks
exist (issue #41): a join to any other name fails with STAT_NO_AP_FOUND, a
wrong password with STAT_WRONG_PASSWORD. Unset, every join succeeds.

The access point (AP_IF) does nothing but remember its settings and print one
line when it starts or stops, so a test can see setup mode begin and end.
"""
import json
import os

STA_IF = 0
AP_IF = 1

STAT_IDLE = 0
STAT_CONNECTING = 1
STAT_GOT_IP = 3
STAT_WRONG_PASSWORD = -3
STAT_NO_AP_FOUND = -2
STAT_CONNECT_FAIL = -1

_fails_left = int(os.environ.get('PICO_SIM_WIFI_FAILS', '0'))
_networks = json.loads(os.environ['PICO_SIM_NETWORKS']) if os.environ.get('PICO_SIM_NETWORKS') else None


class WLAN:
    PM_NONE = 0xa11140
    PM_PERFORMANCE = 0xa11142

    def __init__(self, interface=STA_IF):
        self._if = interface
        self._active = False
        self._connected = False
        self._status = STAT_IDLE
        self._pm = self.PM_PERFORMANCE
        self._ap = {}

    def config(self, *args, **kwargs):
        if 'pm' in kwargs:
            self._pm = kwargs['pm']
        for k in ('ssid', 'key', 'security'):
            if k in kwargs:
                self._ap[k] = kwargs[k]
        if args == ('pm',):
            return self._pm

    def active(self, on=None):
        if on is None:
            return self._active
        if self._if == AP_IF and bool(on) != self._active:
            if on:
                print('SIM-AP up ssid=%s secured=%s' % (self._ap.get('ssid'), 'key' in self._ap), flush=True)
            else:
                print('SIM-AP down', flush=True)
        self._active = bool(on)
        if not on:
            self._connected = False
            self._status = STAT_IDLE

    def connect(self, ssid, password):
        global _fails_left
        if _fails_left > 0:
            _fails_left -= 1
            raise OSError(1, 'EPERM')
        if _networks is None or _networks.get(ssid) == password:
            self._connected, self._status = True, STAT_GOT_IP
        elif ssid in _networks:
            self._connected, self._status = False, STAT_WRONG_PASSWORD
        else:
            self._connected, self._status = False, STAT_NO_AP_FOUND

    def disconnect(self):
        self._connected = False
        self._status = STAT_IDLE

    def isconnected(self):
        return self._connected

    def status(self):
        return self._status

    def ifconfig(self):
        return ('127.0.0.1', '255.0.0.0', '127.0.0.1', '127.0.0.1')
