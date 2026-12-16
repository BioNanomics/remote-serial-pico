#!/usr/bin/env bash
# Bench run of a release build on real hardware (docs/rollout.md, step 3;
# stage 1 of #31, still by hand: someone plugs the board and cuts the power
# when asked). Runs on a laptop and drives the bench Pi over SSH.
#
#   test/bench/release.sh all              every step below, in order
#   test/bench/release.sh <step> [...]     only those steps
#
# Steps: pack install perms flash status relay reconnect capture ota setup
#        breaks power
#
# Needs on the bench: a Pi 4 that can be reflashed or reinstalled, a Pico W
# with GP4 wired to GP5 (UART loopback), plugged into the Pi's USB, and a
# phone for `setup`. Settings come from the environment:
#   PI=user@bench-pi        ssh target (required)
#   ROOT=/opt/remote-serial-pico
#   OUT=bench-results.txt   every PASS / FAIL line goes here too
set -u
cd "$(dirname "$0")/../.."

: "${PI:?set PI to the bench Pi ssh target, e.g. PI=user@bench-pi}"
ROOT=${ROOT:-/opt/remote-serial-pico}
OUT=${OUT:-bench-results.txt}
LOG=$ROOT/data/ptyserver.log
WORK=${WORK:-$(mktemp -d)}
PKG=$WORK/remote-serial-pico.tgz
SSH_OPTS=(-o ConnectTimeout=8 -o ControlMaster=auto -o ControlPath=/tmp/rspb-%C -o ControlPersist=120)
EXPECT_VERSION=$(node -p "require('./package.json').version")
EXPECT_HASH=$(node -e "console.log(require('./src/pi/runtime.js').firmwareHash('src/pico'))")
FAILS=0

pi()    { ssh "${SSH_OPTS[@]}" "$PI" "$@"; }
note()  { echo "$*" | tee -a "$OUT"; }
pass()  { note "PASS  $*"; }
fail()  { note "FAIL  $*"; FAILS=$((FAILS + 1)); }
check() { local what=$1; shift; if "$@"; then pass "$what"; else fail "$what"; fi; }
# A step that needs hands. In a terminal: press Enter. Run unattended (no
# terminal), it waits for $WORK/go to appear: `touch` it when done.
ask() {
    note ">>> $*"
    if [ -t 0 ]; then read -r -p ">>> press Enter when done " _; return; fi
    rm -f "$WORK/go"; note ">>> waiting for: touch $WORK/go"
    until [ -e "$WORK/go" ]; do sleep 2; done; rm -f "$WORK/go"
}
step()  { note ""; note "== $* ($(date '+%F %T'))"; }

loglines() { pi "sudo wc -l < $LOG"; }
# Wait up to $2 seconds for a log line matching $1 after line $3.
wait_log() {
    local pat=$1 secs=$2 from=$3 t=0
    while [ "$t" -lt "$secs" ]; do
        pi "sudo tail -n +$from $LOG | grep -aqE -- \"$pat\"" && return 0
        sleep 5; t=$((t + 5))
    done
    return 1
}
# The bench has one board: the port whose link points at a live pty (old
# links from earlier boards stay behind, pointing at nothing).
board() { pi "find $ROOT/ports -xtype c -printf '%f\\n' | head -1"; }
nodered() { pi "systemctl is-active --quiet nodered && sudo systemctl $1 nodered" || true; }

# Byte checks through the UART loopback, run on the Pi: a marker line, every
# byte value, invalid UTF-8, frame-like bytes, then 20 single-byte round trips.
RELAY_PY='
import os, sys, time, tty, select, statistics
fd = os.open(sys.argv[1], os.O_RDWR | os.O_NOCTTY); tty.setraw(fd)
def drain():
    while select.select([fd], [], [], 0.3)[0]: os.read(fd, 4096)
def trip(data, timeout=8):
    drain(); os.write(fd, data); got = b""; end = time.time() + timeout
    while len(got) < len(data) and time.time() < end:
        if select.select([fd], [], [], 0.2)[0]: got += os.read(fd, 4096)
    return got
ok = True
for name, data in [("marker", b"#255.102.255.A=UP BENCH-MARKER\r\n"), ("all 256 byte values", bytes(range(256))),
                   ("invalid UTF-8", b"\xff\xfe\xc3\x28\xa0\xa1\r\n"), ("frame-like bytes", b"\x7e\x01\x10PING\x7e\r")]:
    got = trip(data); good = got == data; ok &= good
    print(("PASS" if good else "FAIL") + "  relay " + name + ("" if good else " (sent %d, got %r)" % (len(data), got[:40])))
times = []
for i in range(20):
    b = bytes([0x06 if i % 2 else 0x15]); drain(); t0 = time.time(); os.write(fd, b); got = b""
    while time.time() - t0 < 3 and not got:
        if select.select([fd], [], [], 0.05)[0]: got = os.read(fd, 16)
    if got == b: times.append((time.time() - t0) * 1000)
    time.sleep(0.2)
good = len(times) == 20; ok &= good
print(("PASS" if good else "FAIL") + "  single bytes: %d/20 back alone; median %s ms" % (len(times), round(statistics.median(times)) if times else "-"))
sys.exit(0 if ok else 1)
'
relay_once() {
    local name; name=$(board)
    [ -n "$name" ] || { fail "relay: no port under $ROOT/ports"; return; }
    nodered stop
    pi "python3 -c '$RELAY_PY' $ROOT/ports/$name" | while read -r line; do note "$line"; done
    [ "${PIPESTATUS[0]}" -eq 0 ] || FAILS=$((FAILS + 1))
    nodered start
}

s_pack() {
    step "pack: this commit, $EXPECT_VERSION, firmware hash $EXPECT_HASH"
    rm -rf "$WORK/src" && mkdir -p "$WORK/src" && git archive HEAD | tar -x -C "$WORK/src"
    (cd "$WORK/src" && npm pack --pack-destination "$WORK" >/dev/null 2>&1)
    mv "$WORK"/remote-serial-pico-*.tgz "$PKG" 2>/dev/null
    check "package built from $(git rev-parse --short HEAD)" test -s "$PKG"
    [ -z "$(git status --porcelain -- src package.json)" ] || note "note: uncommitted changes in src/ are NOT in the package"
}

s_install() {
    step "install"
    [ -s "$PKG" ] || s_pack
    scp "${SSH_OPTS[@]}" -q "$PKG" "$PI:/tmp/rsp-bench.tgz"
    check "sudo npm i -g" pi "sudo npm i -g /tmp/rsp-bench.tgz >/dev/null 2>&1"
    local out; out=$(pi "sudo remote-serial-pico install 2>&1"); echo "$out" | tail -16 >> "$OUT"
    check "first install exits cleanly" grep -q "^Done\." <<<"$out"
    check "install again changes nothing" bash -c "ssh ${SSH_OPTS[*]} $PI 'sudo remote-serial-pico install 2>&1' | grep -q 'Done. 0 change(s)'"
    out=$(pi "sudo remote-serial-pico doctor 2>&1"); echo "$out" | tail -3 >> "$OUT"
    check "doctor all good" grep -q "All good" <<<"$out"
    check "installed app is $EXPECT_VERSION" bash -c "ssh ${SSH_OPTS[*]} $PI cat $ROOT/app/package.json | grep -q '\"version\": \"$EXPECT_VERSION\"'"
    check "server deploys firmware hash $EXPECT_HASH" pi "sudo grep -a 'deploys has hash' $LOG | tail -1 | grep -q $EXPECT_HASH"
}

s_perms() {
    step "permissions"
    check "nothing under $ROOT is world-writable" bash -c "[ -z \"\$(ssh ${SSH_OPTS[*]} $PI 'sudo find $ROOT -xdev ! -type l ! -type s -perm -0002')\" ]"
    check "key store and TLS key are 0600" pi "[ \"\$(sudo stat -c %a $ROOT/data/pico_secrets.yaml $ROOT/data/tls-key.pem | sort -u)\" = 600 ]"
}

s_flash() {
    step "flash: a blank board, kill switch off, then on"
    local marker=$ROOT/firmware/autoflash-enabled was_on=0
    pi "test -e $marker" && was_on=1
    pi "sudo rm -f $marker"
    ask "Erase the Pico (flash_nuke.uf2, or hold BOOTSEL), then plug it into the Pi WHILE HOLDING BOOTSEL"
    sleep 20
    check "kill switch off: the board is left alone in BOOTSEL (2e8a:0003)" pi "lsusb | grep -q 2e8a:0003"
    pi "sudo touch $marker"
    local from; from=$(loglines)
    ask "Kill switch is now ON. Unplug the Pico and plug it in again WHILE HOLDING BOOTSEL"
    local t0=$SECONDS
    check "auto-flashed, deployed and registered on hash $EXPECT_HASH within 4 min" \
        wait_log "registered: .*hash $EXPECT_HASH.*authenticated" 240 "$from"
    note "      blank board to registered: $((SECONDS - t0)) s"
    [ "$was_on" = 1 ] || pi "sudo rm -f $marker"
    note "      kill switch put back to $([ "$was_on" = 1 ] && echo on || echo off)"
}

s_status() {
    step "status"
    local out name; out=$(pi "sudo remote-serial-pico status 2>&1"); echo "$out" >> "$OUT"; name=$(board)
    check "status shows firmware $EXPECT_VERSION" grep -q "$EXPECT_VERSION" <<<"$out"
    check "status shows hash $EXPECT_HASH" grep -q "$EXPECT_HASH" <<<"$out"
    out=$(pi "sudo remote-serial-pico ctl $name status 2>&1"); echo "$out" >> "$OUT"
    check "ctl $name status answers" grep -qi "free\|uptime\|fw" <<<"$out"
}

s_relay() { step "relay through the real chain, over TLS"; relay_once; }

s_reconnect() {
    step "reconnect after the server restarts"
    local from; from=$(loglines)
    pi "sudo systemctl restart ptyserver"
    check "board registered again within 90 s" wait_log "registered: .*authenticated" 90 "$from"
    relay_once
}

s_capture() {
    step "capture: no plaintext on the WiFi"
    pi "command -v tcpdump >/dev/null" || { fail "tcpdump is not installed on the Pi (sudo apt install tcpdump)"; return; }
    local name; name=$(board)
    pi "sudo rm -f /tmp/bench.pcap; (sudo timeout 25 tcpdump -i wlan0 -w /tmp/bench.pcap tcp port 50000 >/dev/null 2>&1 &)"
    sleep 3; relay_once; sleep 3
    pi "sudo pkill -INT -f 'tcpdump -i wlan0 -w /tmp/bench.pcap' || true"; sleep 2
    check "capture has packets" pi "[ \$(sudo tcpdump -r /tmp/bench.pcap 2>/dev/null | wc -l) -gt 10 ]"
    check "capture never contains the marker" pi "! sudo grep -aq BENCH-MARKER /tmp/bench.pcap"
    check "capture never contains the board's serial id" pi "! sudo grep -aq $name /tmp/bench.pcap"
}

s_ota() {
    step "update over the air: to a test build and back"
    local name app=$ROOT/app/src/pico/main.py from; name=$(board)
    pi "sudo mv /etc/udev/rules.d/99-pico.rules /tmp/99-pico.rules.paused && sudo udevadm control --reload"   # a restart must not trigger a USB deploy
    pi "sudo cp $app /tmp/main.py.release && sudo sed -i \"s/^FIRMWARE_VERSION = .*/FIRMWARE_VERSION = '$EXPECT_VERSION-bench'/\" $app && sudo systemctl restart ptyserver"
    sleep 3; from=$(loglines)
    pi "sudo remote-serial-pico ctl $name update" >> "$OUT" 2>&1
    check "updated to the test build and registered on it" wait_log "registered: .*firmware $EXPECT_VERSION-bench" 180 "$from"
    pi "sudo cp /tmp/main.py.release $app && sudo systemctl restart ptyserver"
    sleep 3; from=$(loglines)
    pi "sudo remote-serial-pico ctl $name update" >> "$OUT" 2>&1
    check "updated back and registered on hash $EXPECT_HASH" wait_log "registered: .*hash $EXPECT_HASH" 180 "$from"
    pi "sudo mv /tmp/99-pico.rules.paused /etc/udev/rules.d/99-pico.rules && sudo udevadm control --reload"
    check "USB rule restored" pi "test -e /etc/udev/rules.d/99-pico.rules"
    relay_once
}

s_setup() {
    step "setup mode (needs a phone)"
    local name level from; name=$(board)
    level=$(pi "sudo grep -E '^PicoSecurity(\\.$name)?:' $ROOT/config.yaml | tail -1 | awk '{print \$2}' | tr -d \"'\\\"\"")
    note "      security level for $name: ${level:-high (default)}"
    from=$(loglines)
    pi "sudo $ROOT/venv/bin/rshell -p /dev/ttyACM0 repl '~ import wifi_store ~ wifi_store.request_setup() ~ import machine ~ machine.reset() ~' >/dev/null 2>&1"
    if [ -z "$level" ] || [ "$level" = high ]; then
        check "level high: setup refused, board back on its network and registered" wait_log "registered: .*authenticated" 120 "$from"
        note "      (set PicoSecurity.$name: secure in config.yaml and replug the board to test the phone flow)"
        return
    fi
    ask "On the phone: join Pico-Setup-${name: -6}, open the page (or http://192.168.4.1/), $([ "$level" = secure ] && echo 'choose a passcode, try to change it again (must be refused), ')then enter the office WiFi"
    check "board joined from the page and registered again" wait_log "registered: .*authenticated" 180 "$from"
    relay_once
}

s_breaks() {
    step "doctor notices what is broken"
    pi "sudo systemctl stop ptyserver"
    check "doctor: service stopped" bash -c "! ssh ${SSH_OPTS[*]} $PI 'sudo remote-serial-pico doctor 2>&1' | grep -q 'All good'"
    pi "sudo systemctl start ptyserver"
    pi "sudo chmod 777 $ROOT/data"
    check "doctor: world-writable data dir" bash -c "! ssh ${SSH_OPTS[*]} $PI 'sudo remote-serial-pico doctor 2>&1' | grep -q 'All good'"
    pi "sudo mv $ROOT/firmware/RPI_PICO_W.uf2 /tmp/RPI_PICO_W.uf2.bench"
    check "doctor: firmware cache missing" bash -c "! ssh ${SSH_OPTS[*]} $PI 'sudo remote-serial-pico doctor 2>&1' | grep -q 'All good'"
    pi "sudo mv /tmp/RPI_PICO_W.uf2.bench $ROOT/firmware/RPI_PICO_W.uf2"
    pi "sudo remote-serial-pico install >/dev/null 2>&1"
    check "install repairs it; doctor all good again" bash -c "ssh ${SSH_OPTS[*]} $PI 'sudo remote-serial-pico doctor 2>&1' | grep -q 'All good'"
}

s_power() {
    step "power cut"
    # Only a registration logged after this line counts: the log survives the
    # reboot and already holds earlier ones.
    local from; from=$(($(loglines) + 1))
    ask "Pull the Pi's power cable, wait 10 seconds, plug it back in"
    local t0=$SECONDS t=0
    until pi true 2>/dev/null; do sleep 5; t=$((t + 5)); [ $t -gt 300 ] && break; done
    check "Pi back on SSH within 5 min" pi true
    note "      Pi back after $((SECONDS - t0)) s"
    # SSH answers before the service starts: it waits for the Pi's WiFi address.
    t=0; until pi "systemctl is-active --quiet ptyserver" || [ $t -ge 180 ]; do sleep 5; t=$((t + 5)); done
    check "service started by itself after boot" pi "systemctl is-active --quiet ptyserver"
    check "board registered again after the power cut" wait_log "registered: .*hash $EXPECT_HASH.*authenticated" 180 "$from"
    note "      service and board back $((SECONDS - t0)) s after the power came back"
    relay_once
    check "doctor all good after the power cut" bash -c "ssh ${SSH_OPTS[*]} $PI 'sudo remote-serial-pico doctor 2>&1' | grep -q 'All good'"
}

STEPS=(pack install perms flash status relay reconnect capture ota setup breaks power)
[ $# -gt 0 ] || { sed -n '2,20p' "$0"; exit 2; }
[ "$1" = all ] && set -- "${STEPS[@]}"
note "# bench run of $(git rev-parse --short HEAD) ($EXPECT_VERSION, hash $EXPECT_HASH) on $PI, $(date '+%F %T')"
pi true || { fail "cannot reach $PI over SSH"; exit 1; }
for s in "$@"; do
    declare -f "s_$s" >/dev/null || { echo "unknown step: $s"; exit 2; }
    "s_$s"
done
note ""; note "# $FAILS failure(s)"
[ "$FAILS" -eq 0 ]
