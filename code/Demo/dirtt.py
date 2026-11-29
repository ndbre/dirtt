#!/usr/bin/env python3
"""
dirtt.py - D.I.R.T.T. demo day: every subsystem demo in one program, picked with the LoRa
Bonnet's three buttons (or the keyboard).

    python3 dirtt.py base       on the base Pi (Pi 5)
    python3 dirtt.py rover      on the rover Pi (Pi 3 B)
    Rehearse on one computer: add --sim to both (UDP instead of radios, fake motors and sensors).

Normally the dirtt-demo service starts it at boot inside tmux (see install_service.sh), so no
laptop is needed. To watch it or type: tmux attach -t dirtt   (leave again: Ctrl+B, then D).

BUTTONS (A, B, C on the Bonnet; the keyboard's a, b, c do the same)
    Menu:     A = up, B = down, C = choose.   Keyboard: 1-9 and 0 (= 10) jump straight to an item.
    In demo:  C = the demo's main action (the screen says what), A/B = extras,
              HOLD C about 1 s = stop and go back to the menu (keyboard: q).

The base is in charge: choose a demo on the base and the rover follows over LoRa. Choosing on the
rover works too (the base follows when it hears it). If the rover missed the choice, it still
joins as soon as it hears that demo's traffic.

MENU
  1 DC1 delivery      Data & Control 1: TEST / OK / RESULT, >= 90 % delivered (500 m)
  2 DC2 dead link     Data & Control 2: base radio off -> rover shows LINK LOST within 20 s
  3 DC3 results CSV   Data & Control 3: >= 90 % of results logged with time + GPS, heat map
  4 Soil probe cycle  insert, read, retract in <= 10 min with all 4 values; meter check after
  5 Soil rock stop    probe stops on something solid and retracts, 5 trials
  6 Drive timed run   straight run over a marked distance: speed >= 0.5 m/s (also the ramp)
  7 Remote control    drive and probe from the keyboard (the base.py / rover.py demo)
  8 Info / IP         each Pi's IP address, power (under-voltage) and uptime
  9 Shut down rover
 10 Shut down base    (base menu only)

AFTERWARDS (on any computer with the logs)
  python3 dirtt.py report1 BASE_LOG ROVER_LOG [--distance "500 m"]   DC1, from both Pis' logs
  python3 dirtt.py report2 ROVER_LOG [BASE_LOG]                      DC2 detection times
  python3 dirtt.py check3 [RUN_FOLDER]                               DC3 line-by-line check
  python3 dirtt.py soil-report SOIL_CSV        after typing the meter's readings into the CSV

Data & Control 1-3 are the team's demo1/2/3 scripts (demo_common.py), folded in. Logs go to
~/demo_logs on each Pi; the base also shows them at http://<base>.local:8080.
Needs link.py, rover.py, base.py and heatmap.py next to this file.
"""
import argparse
import collections
import csv
import functools
import glob
import http.server
import math
import os
import queue
import random
import re
import select
import signal
import socket
import statistics
import struct
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime

import link as L

# =================================================================================================
# SETTINGS
# =================================================================================================
HOME = os.path.expanduser("~")
LOG_DIR = os.path.join(HOME, "demo_logs")
FONT = os.path.join(HOME, "font5x8.bin")
WEB_PORT = 8080                 # base only: http://<base>.local:8080
SPREADING_FACTOR = 7            # LoRa SF, the SAME on both Pis. 9 = more range, slower.
BUTTON_PINS = {"A": 5, "B": 6, "C": 12}   # LoRa Bonnet buttons (BCM)
HOLD_S = 1.0                    # hold C this long = back to the menu
BEACON_S = 3.0                  # base -> rover "I'm in the menu" every 3 s
LINK_OK_S = 10.0                # menu shows "link OK" if the other Pi was heard this recently

# ---- Data & Control (the team's rubric numbers) ----
DC1_MESSAGES = 100              # half TEST (base -> rover), half RESULT (rover -> base)
DC1_PASS_PCT = 90.0
MAX_TRIES = 5                   # each TEST / RESULT is sent at most this many times
REPLY_DELAY = 0.1               # pause before answering, so the sender is back in receive mode
DC2_HB_PERIOD = 5.0             # heartbeat every 5 s
DC2_MISS_LIMIT = 3              # 3 missed in a row = LINK LOST
DC2_GRACE_S = 1.0               # a beat counts as missed this long after it was due
DC2_LIMIT_S = 20.0              # requirement: detected within 20 s
DC3_POINTS = 20
DC3_INTERVAL_S = 5.0
DC3_COLS = 5                    # simulated GPS: a snaking 5-wide grid ...
DC3_SPACING_M = 100.0           # ... 100 m apart
DC3_PASS_PCT = 90.0
GPS_ORIGIN = (33.4550, -88.7900)   # PLACEHOLDER: the demo field's corner from a map app
DC_SENSOR = "auto"              # soil values in DC RESULTs: "auto" (real sensor if it answers),
                                #   "real", or "fake" (made-up values with a pattern)

# ---- Soil sensing ----
CYCLE_LIMIT_S = 600.0           # insert + read + retract within 10 min
ROCK_TRIALS = 5                 # 5 of 5 must pass
ROCK_TRAVEL_LIMIT_MM = 10.0     # stop within 10 mm of travel
ACT_SPEED_MM_S = 13.5           # PLACEHOLDER: 203 mm (8 in) / seconds for one full stroke
REF_TOL_PCT = 15.0              # moisture, EC, temperature within 15 % of the meter
PH_TOL = 0.5                    # pH within +/- 0.5 of the meter (team decision, not 15 %)

# ---- Drivetrain ----
RUN_PCT = 100                   # throttle for the timed run (A / B change it on the base)
RUN_MAX_S = 20.0                # safety: the run stops by itself after 20 s
COURSE_M = 5.0                  # marked distance for the speed run (tape it out)
SPEED_PASS_M_S = 0.5

# =================================================================================================
# MENU ITEMS
# =================================================================================================
DC1, DC2, DC3, SOIL, ROCK, DRIVE, REMOTE, INFO, OFF_ROVER, OFF_BASE = range(1, 11)
NAMES = {0: "menu", DC1: "DC1 delivery", DC2: "DC2 dead link", DC3: "DC3 results CSV",
         SOIL: "Soil probe cycle", ROCK: "Soil rock stop", DRIVE: "Drive timed run",
         REMOTE: "Remote control", INFO: "Info / IP", OFF_ROVER: "Shut down rover",
         OFF_BASE: "Shut down base"}
SHARED = (DC1, DC2, DC3, SOIL, ROCK, DRIVE, REMOTE)     # both Pis run their half
NEEDS_MOTORS = (SOIL, ROCK, DRIVE, REMOTE)
BASE_MENU = list(range(1, 11))
ROVER_MENU = list(range(1, 10))

# =================================================================================================
# MESSAGES  (link.py uses 1-5; the team's demo scripts 0x21-0x25; the menu 0x30-0x33)
# =================================================================================================
MSG_TEST, MSG_OK, MSG_RESULT, MSG_DONE, MSG_HB = 0x21, 0x22, 0x23, 0x24, 0x25
MSG_SELECT, MSG_BEACON, MSG_DCMD, MSG_REPORT = 0x30, 0x31, 0x32, 0x33
MSG_NAMES = {MSG_TEST: "TEST", MSG_OK: "OK", MSG_RESULT: "RESULT", MSG_DONE: "DONE",
             MSG_HB: "HEARTBEAT"}

TEST_FMT = "<BHBI"            # type, seq, attempt, sender clock (s)
OK_FMT = "<BBH"               # type, type being confirmed, seq
RESULT_FMT = "<BHBIiiHhHH"    # type, seq, attempt, rover clock, lat*1e6, lon*1e6,
                              #   moisture*10, temp*10, EC, pH*10   (23 bytes)
DONE_FMT = "<BH"              # type, how many were scripted
HB_FMT = "<BHI"               # type, seq, base clock (s)
SELECT_FMT = "<BB"            # type, menu item (0 = back to the menu)
BEACON_FMT = "<BBB"           # type, sender's menu item (0 = in the menu), seq
DCMD_FMT = "<BBBB"            # type, seq, menu item, command   (+ arguments)
REPORT_FMT = "<BB"            # type, kind                      (+ payload)

C_START, C_TRIAL, C_ABORT, C_RAISE, C_INFO, C_SHUTDOWN = 1, 2, 3, 4, 5, 6
R_DC1, R_DC2, R_PHASE, R_SOIL, R_ROCK, R_INFO = 1, 2, 3, 4, 5, 6
DC3_START_FMT = "<HHBH"       # points, interval (tenths of s), columns, spacing (m)
PHASE_FMT = "<HBf"            # trial, phase, seconds since the trial started
SOIL_FMT = "<HBffffBffff"     # trial, outcome, total, down, settle+read, up (s), readings,
                              #   moisture, temp, EC, pH
ROCK_FMT = "<HBffff"          # trial, outcome, detect->stop (s), travel after detect (mm),
                              #   peak tilt (deg), retract (s)
OUT_OK, OUT_BLOCKED, OUT_NOT_BLOCKED, OUT_FAILED, OUT_ABORTED, OUT_NO_TILT = range(6)
OUT_NAMES = {OUT_OK: "ok", OUT_BLOCKED: "blocked", OUT_NOT_BLOCKED: "NOT blocked",
             OUT_FAILED: "no good readings", OUT_ABORTED: "stopped", OUT_NO_TILT: "no tilt sensor"}
PHASE_SHORT = {1: "going down", 2: "reading soil", 3: "coming up", 4: "level check"}


def ack_wait(sf):
    """How long to wait for an OK before resending. Longer at higher spreading factors."""
    return 0.4 + 0.15 * 2 ** (sf - 7)


def _u16(v):
    return max(0, min(0xFFFF, int(round(v))))


def _s16(v):
    return max(-0x8000, min(0x7FFF, int(round(v))))


def pack_test(seq, attempt):
    return struct.pack(TEST_FMT, MSG_TEST, seq & 0xFFFF, attempt, int(time.time()) & 0xFFFFFFFF)


def pack_ok(of_type, seq):
    return struct.pack(OK_FMT, MSG_OK, of_type, seq & 0xFFFF)


def pack_result(seq, attempt, r):
    return struct.pack(RESULT_FMT, MSG_RESULT, seq & 0xFFFF, attempt,
                       int(r["rover_time"]) & 0xFFFFFFFF,
                       int(round(r["lat"] * 1e6)), int(round(r["lon"] * 1e6)),
                       _u16(r["moisture_pct"] * 10), _s16(r["temp_c"] * 10),
                       _u16(r["ec_uScm"]), _u16(r["ph"] * 10))


def pack_done(count):
    return struct.pack(DONE_FMT, MSG_DONE, count & 0xFFFF)


def pack_hb(seq):
    return struct.pack(HB_FMT, MSG_HB, seq & 0xFFFF, int(time.time()) & 0xFFFFFFFF)


def parse(p):
    """A Data & Control packet -> dict with "type" and its fields, or None."""
    if not p:
        return None
    t = p[0]
    try:
        if t == MSG_TEST:
            _, seq, att, clk = struct.unpack(TEST_FMT, p[:struct.calcsize(TEST_FMT)])
            return {"type": t, "seq": seq, "attempt": att, "clock": clk}
        if t == MSG_OK:
            _, of, seq = struct.unpack(OK_FMT, p[:struct.calcsize(OK_FMT)])
            return {"type": t, "of": of, "seq": seq}
        if t == MSG_RESULT:
            f = struct.unpack(RESULT_FMT, p[:struct.calcsize(RESULT_FMT)])
            return {"type": t, "seq": f[1], "attempt": f[2], "rover_time": f[3],
                    "lat": f[4] / 1e6, "lon": f[5] / 1e6, "moisture_pct": f[6] / 10.0,
                    "temp_c": f[7] / 10.0, "ec_uScm": f[8], "ph": f[9] / 10.0}
        if t == MSG_DONE:
            _, count = struct.unpack(DONE_FMT, p[:struct.calcsize(DONE_FMT)])
            return {"type": t, "count": count}
        if t == MSG_HB:
            _, seq, clk = struct.unpack(HB_FMT, p[:struct.calcsize(HB_FMT)])
            return {"type": t, "seq": seq, "clock": clk}
    except struct.error:
        return None
    return None


def bits(seqs, n):
    b = bytearray((n + 7) // 8)
    for s in seqs:
        if 1 <= s <= n:
            b[(s - 1) // 8] |= 1 << ((s - 1) % 8)
    return bytes(b)


def unbits(b, n):
    return {s for s in range(1, n + 1) if (s - 1) // 8 < len(b) and b[(s - 1) // 8] >> ((s - 1) % 8) & 1}


# =================================================================================================
# LOGS
# =================================================================================================
_say_lock = threading.Lock()
RECENT = collections.deque(maxlen=40)       # for the base's web page
QUIET = [False]                             # True while the remote-control screen is up


def say(msg):
    """Print with a time stamp. Never crashes if the terminal has gone away."""
    line = f"{datetime.now():%H:%M:%S} {msg}"
    with _say_lock:
        RECENT.append(line)
        if not QUIET[0]:
            try:
                print(line, flush=True)
            except (OSError, ValueError):
                pass


def log_file(name, ext="csv"):
    os.makedirs(LOG_DIR, exist_ok=True)
    return os.path.join(LOG_DIR, f"{name}_{datetime.now():%Y%m%d_%H%M%S}.{ext}")


class EventLog:
    """One CSV row per event, flushed at once so nothing is lost if the power goes."""
    FIELDS = ["time", "epoch", "event", "msg", "seq", "attempt", "rssi", "snr", "note"]

    def __init__(self, path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.path = path
        self.f = open(path, "a", newline="")
        self.w = csv.writer(self.f)
        if self.f.tell() == 0:
            self.w.writerow(self.FIELDS)

    def __call__(self, event, msg="", seq="", attempt="", rssi=None, snr=None, note=""):
        now = time.time()
        self.w.writerow([datetime.fromtimestamp(now).isoformat(timespec="milliseconds"),
                         f"{now:.3f}", event, msg, seq, attempt,
                         "" if rssi is None else rssi, "" if snr is None else snr, note])
        self.f.flush()

    def close(self):
        try:
            self.f.close()
        except Exception:
            pass


class CsvTable:
    """A results table that is written row by row (survives a power cut)."""

    def __init__(self, path, fields):
        self.path, self.fields = path, fields
        with open(path, "w", newline="") as f:
            csv.writer(f).writerow(fields)

    def add(self, row):
        with open(self.path, "a", newline="") as f:
            csv.DictWriter(f, fieldnames=self.fields).writerow(row)
            f.flush()
            os.fsync(f.fileno())


def read_log(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


# =================================================================================================
# POSITION AND MADE-UP SOIL VALUES (Data & Control demos)
# =================================================================================================
M_PER_DEG_LAT = 111_320.0


def grid_point(i, cols, spacing_m):
    """i-th sample point on a snaking grid (the path never doubles back). Returns east, north m."""
    row, col = divmod(i, cols)
    if row % 2:
        col = cols - 1 - col
    return col * spacing_m, row * spacing_m


def to_latlon(east_m, north_m, origin=GPS_ORIGIN):
    lat0, lon0 = origin
    return (lat0 + north_m / M_PER_DEG_LAT,
            lon0 + east_m / (M_PER_DEG_LAT * math.cos(math.radians(lat0))))


def to_east_north(lat, lon, origin):
    lat0, lon0 = origin
    return ((lon - lon0) * M_PER_DEG_LAT * math.cos(math.radians(lat0)),
            (lat - lat0) * M_PER_DEG_LAT)


def get_position(i, cols=DC3_COLS, spacing_m=DC3_SPACING_M):
    """Where sample i was taken. SIMULATED until the GPS is installed (Design II).
    TODO: read the flight controller's GLOBAL_POSITION_INT over MAVLink instead."""
    east, north = grid_point(i, cols, spacing_m)
    lat, lon = to_latlon(east, north)
    return lat, lon, east, north


def fake_soil(east_m, north_m):
    return {"moisture_pct": round(18 + 0.03 * east_m + random.uniform(-1, 1), 1),
            "temp_c": round(18 + random.uniform(-0.4, 0.4), 1),
            "ec_uScm": int(250 + 0.8 * north_m + random.uniform(-20, 20)),
            "ph": round(min(7.6, 5.6 + 0.004 * (east_m + north_m)) + random.uniform(-0.1, 0.1), 1)}


# =================================================================================================
# THIS PI: IP address, power, uptime
# =================================================================================================
def sh(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout.strip()
    except Exception:
        return ""


def info_lines():
    lines = [socket.gethostname()]
    ips = [ip for ip in sh(["hostname", "-I"]).split() if ":" not in ip]
    lines += ips or ["no IP address"]
    m = re.search(r"0x([0-9a-fA-F]+)", sh(["vcgencmd", "get_throttled"]))
    if m:
        v = int(m.group(1), 16)
        lines.append("LOW VOLTAGE NOW" if v & 1 else ("low voltage earlier" if v & 0x10000 else "power OK"))
    extra = []
    try:
        up = float(open("/proc/uptime").read().split()[0])
        extra.append(f"up {int(up // 3600)}h{int(up % 3600 // 60):02d}m")
    except Exception:
        pass
    try:
        extra.append(f"{int(open('/sys/class/thermal/thermal_zone0/temp').read()) / 1000:.0f} C")
    except Exception:
        pass
    if extra:
        lines.append(" ".join(extra))
    return lines


# =================================================================================================
# BUTTONS AND KEYBOARD
# =================================================================================================
class Buttons:
    """The Bonnet's A/B/C buttons (pulled up, pressed = low), polled 50 times a second.
    Events: "A", "B", "C" on release; "HOLD" once when C has been held for HOLD_S."""

    def __init__(self, sim):
        self.q = queue.Queue()
        self.pins = {}
        if sim:
            return
        try:
            import board
            import digitalio
            for name, n in BUTTON_PINS.items():
                d = digitalio.DigitalInOut(getattr(board, f"D{n}"))
                d.direction = digitalio.Direction.INPUT
                d.pull = digitalio.Pull.UP
                self.pins[name] = d
        except Exception as e:
            say(f"buttons not available ({e}); use the keyboard")
            self.pins = {}
        if self.pins:
            threading.Thread(target=self._loop, name="buttons", daemon=True).start()

    def _loop(self):
        down = {k: None for k in self.pins}
        held = set()
        while True:
            now = time.monotonic()
            for k, d in self.pins.items():
                try:
                    pressed = not d.value
                except Exception:
                    continue
                if pressed and down[k] is None:
                    down[k] = now
                elif pressed and k == "C" and k not in held and now - down[k] >= HOLD_S:
                    held.add(k)
                    self.q.put("HOLD")
                elif not pressed and down[k] is not None:
                    if k not in held and now - down[k] >= 0.03:      # 30 ms debounce
                        self.q.put(k)
                    down[k] = None
                    held.discard(k)
            time.sleep(0.02)


class Keys:
    """The keyboard as a stand-in for the buttons. In a terminal (or tmux), single key presses;
    otherwise (piped input, for testing) one key per line."""
    MAP = {"a": "A", "b": "B", "c": "C", " ": "C", "q": "HOLD", "Q": "HOLD", "\x1b": "HOLD"}

    def __init__(self):
        self.fd = sys.stdin.fileno() if sys.stdin and not sys.stdin.closed else None
        self.tty = bool(self.fd is not None and os.isatty(self.fd))
        self.old = None
        self.eof = self.fd is None
        self.resume()

    def resume(self):
        if self.tty:
            import termios
            import tty
            try:
                self.old = termios.tcgetattr(self.fd)
                tty.setcbreak(self.fd)
            except termios.error:
                self.tty = False

    def pause(self):
        if self.tty and self.old is not None:
            import termios
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)

    def _event(self, s):
        s = s.strip() if not self.tty else s
        if s in self.MAP:
            return self.MAP[s]
        if s.isdigit() and s:
            return s
        return None

    def poll(self):
        if self.eof:
            return []
        evs = []
        try:
            while select.select([self.fd], [], [], 0)[0]:
                if self.tty:
                    data = os.read(self.fd, 32).decode(errors="ignore")
                    for ch in data:
                        e = self._event(ch)
                        if e:
                            evs.append(e)
                    break
                line = sys.stdin.readline()
                if not line:
                    self.eof = True
                    break
                e = self._event(line)
                if e:
                    evs.append(e)
        except (OSError, ValueError):
            self.eof = True
        return evs


# =================================================================================================
# THE PROGRAM
# =================================================================================================
class App:
    def __init__(self, role, args):
        self.role, self.args, self.sim = role, args, args.sim
        self.is_base = role == "base"
        self.peer = "rover" if self.is_base else "base"
        node = L.BASE_NODE if self.is_base else L.ROVER_NODE
        self.radio, self.display = L.make_radio(node, sim=args.sim, sim_loss=args.sim_loss)
        if not args.sim and SPREADING_FACTOR != 7:
            self.radio.spreading_factor = SPREADING_FACTOR
        self.wait = ack_wait(SPREADING_FACTOR)
        self.buttons = Buttons(args.sim)
        self.keys = Keys()
        self.current, self.menu_pos = 0, 0
        self.next_demo, self.stop_flag, self.from_peer = None, False, False
        self.inbox = collections.deque()
        self.peer_heard = self.peer_acked = None
        self.info_requested = self.shutdown_requested = False
        self.dcmd_seq, self.last_dcmd, self.beacon_seq = random.randrange(256), (None, 0.0), 0
        self._shown, self._last_radio_error = None, None
        self.hw_ok, self.rv = True, None
        os.makedirs(LOG_DIR, exist_ok=True)
        if not self.is_base:
            self._rover_hardware()
        b = self.is_base
        self.fns = {0: self.menu,
                    DC1: self.dc1_base if b else self.dc1_rover,
                    DC2: self.dc2_base if b else self.dc2_rover,
                    DC3: self.dc3_base if b else self.dc3_rover,
                    SOIL: (lambda: self.soil_base(False)) if b else (lambda: self.soil_rover(False)),
                    ROCK: (lambda: self.soil_base(True)) if b else (lambda: self.soil_rover(True)),
                    DRIVE: self.drive_base if b else self.drive_rover,
                    REMOTE: self.remote_base if b else self.remote_rover,
                    INFO: self.info, OFF_ROVER: self.off_rover, OFF_BASE: self.off_self}
        if self.is_base:
            Web(self).start()

    # ---------------- rover hardware ----------------
    def _rover_hardware(self):
        global R
        import rover as R
        os.makedirs(R.DATA_DIR, exist_ok=True)
        if self.args.fast:
            R.EXTEND_S, R.RETRACT_S, R.SETTLE_S, R.READ_S, R.READ_INTERVAL_S = 1.0, 1.0, 0.2, 1.0, 0.2
        if self.sim:
            self.pi = R.FakePi()
        else:
            self.pi = None
            try:
                import pigpio
                self.pi = pigpio.pi()
            except ImportError:
                pass
            if self.pi is None or not self.pi.connected:
                say("NO MOTOR CONTROL: can't reach pigpio (sudo systemctl enable --now pigpiod). "
                    "Data & Control demos still work.")
                self.pi, self.hw_ok = R.FakePi(), False
        self.motors = R.Mddrc10(self.pi)       # sends 1500 us at once: the MDDRC10 captures "stop"
        self.act = R.Drv8871(self.pi) if R.ACT_DRIVER == "drv8871" else None
        self.imu = R.open_imu(self.sim)
        self.sensor = R.SoilSensor(sim=self.sim)
        self.rv = R.Rover(self.radio, self.display, self.motors, self.sensor, self.imu, self.act)

    def safe_stop(self):
        if self.rv is not None:
            self.rv.stop_all()

    def shutdown_hardware(self):
        if self.rv is None:
            return
        try:
            self.rv.stop_all()
            self.motors.shutdown()
            if self.act:
                self.act.shutdown()
            self.sensor.close()
            self.pi.stop()
        except Exception:
            pass

    # ---------------- screen, buttons ----------------
    def show(self, *lines):
        lines = tuple(str(x)[:21] for x in lines)
        if lines == self._shown:
            return
        self._shown = lines
        L.show(self.display, FONT, *lines)
        if self.args.show_oled:
            say("[oled] " + " | ".join(lines))

    def events(self):
        evs = []
        while True:
            try:
                evs.append(self.buttons.q.get_nowait())
            except queue.Empty:
                break
        evs += self.keys.poll()
        if "HOLD" in evs:
            self.stop_flag, self.from_peer = True, False
        return [e for e in evs if e != "HOLD"]

    def alive(self):
        return not self.stop_flag

    def wait_for(self, key="C", ack=True, idle=None):
        """Wait for a button (True) or for 'back to the menu' (False). idle() runs each pass."""
        while self.alive():
            if key in self.events():
                return True
            if idle:
                idle()
            self.rx(0.1, ack=ack)
        return False

    def link_ok(self):
        t = self.peer_acked if self.is_base else self.peer_heard
        return t is not None and time.monotonic() - t < LINK_OK_S

    # ---------------- radio ----------------
    def _radio_error(self, e):
        if str(e) != self._last_radio_error:
            say(f"radio error: {e}")
            self._last_radio_error = str(e)

    def handle_control(self, p):
        """Menu traffic, which can arrive during any demo. True = dealt with here."""
        t = p[0]
        if t == MSG_SELECT and len(p) >= 2:
            if p[1] != self.current:
                self._switch(p[1], f"the {self.peer} chose it")
            return True
        if t == MSG_BEACON and len(p) >= 3:
            if not self.is_base and p[1] == 0 and self.current in SHARED:
                self._switch(0, "the base is in the menu")
            return True
        if t == MSG_DCMD and len(p) >= 4:
            item, cmd = p[2], p[3]
            if cmd == C_INFO:
                self.info_requested = True
                return True
            if cmd == C_SHUTDOWN:
                self.shutdown_requested = True
                if self.current != 0:
                    self._switch(0, "shut-down requested")
                return True
            if not self.is_base and item != self.current and item in SHARED:
                self.inbox.append(p)                       # run it once we're there
                self._switch(item, "the base sent a command for it")
                return True
            return False
        if not self.is_base:                               # join what the base is already doing
            follow = None
            if self.current == 0:
                follow = {MSG_TEST: DC1, MSG_HB: DC2, L.MSG_DRIVE: DRIVE,
                          L.MSG_HEARTBEAT: REMOTE, L.MSG_CMD: REMOTE}.get(t)
            elif self.current == DRIVE and t in (L.MSG_HEARTBEAT, L.MSG_CMD):
                follow = REMOTE
            if follow:
                self.inbox.append(p)
                self._switch(follow, "the base is already running it")
                return True
        return False

    def _switch(self, item, why):
        if self.stop_flag and self.next_demo is not None:
            return
        self.next_demo, self.stop_flag, self.from_peer = item, True, True
        say(f"-> {NAMES.get(item, item)}: {why}")

    def rx(self, timeout, ack=False):
        """One packet for the current demo (raw bytes), or None."""
        if self.stop_flag:
            time.sleep(min(timeout, 0.05))
            return None
        if self.inbox:
            return self.inbox.popleft()
        try:
            p = self.radio.receive(with_ack=ack, timeout=max(0.01, timeout))
        except Exception as e:
            self._radio_error(e)
            time.sleep(0.3)
            return None
        if not p or len(p) < 2:
            return None
        self.peer_heard = time.monotonic()
        if self.handle_control(p):
            return None
        return p

    def tx(self, data, broadcast=False):
        try:
            if broadcast:
                self.radio.send(data, keep_listening=True, destination=L.BROADCAST)
            else:
                self.radio.send(data, keep_listening=True)
            return True
        except Exception as e:
            self._radio_error(e)
            return False

    def rsend(self, data, retries=5):
        """Send and wait for the radio's ACK, resending up to `retries` times."""
        def on_packet(p):
            if len(p) < 2:
                return
            self.peer_heard = time.monotonic()
            if not self.handle_control(p):
                self.inbox.append(p)
        try:
            ok = L.reliable_send(self.radio, data, on_packet, retries=retries, ack_wait=self.wait)
        except Exception as e:
            self._radio_error(e)
            return False
        if ok:
            self.peer_acked = self.peer_heard = time.monotonic()
        return ok

    def dcmd(self, item, cmd, args=b""):
        self.dcmd_seq = (self.dcmd_seq + 1) & 0xFF
        return self.rsend(struct.pack(DCMD_FMT, MSG_DCMD, self.dcmd_seq, item, cmd) + args)

    def new_dcmd(self, p):
        """A command for this demo, not a resend we already acted on: (command, args) or None."""
        if p is None or p[0] != MSG_DCMD or len(p) < 4:
            return None
        seq, when = self.last_dcmd
        if p[1] == seq and time.monotonic() - when < 30:     # a resend of one we already ran
            return None
        self.last_dcmd = (p[1], time.monotonic())
        return p[3], p[4:]

    def report(self, kind, payload=b""):
        return self.rsend(struct.pack(REPORT_FMT, MSG_REPORT, kind) + payload)

    def announce(self, item):
        ok = self.rsend(struct.pack(SELECT_FMT, MSG_SELECT, item), retries=3)
        say(f"told the {self.peer}: {NAMES.get(item, item)}"
            + ("" if ok else "  (no answer: it joins when it hears the demo)"))
        return ok

    # ---------------- main loop ----------------
    def run(self):
        say(f"D.I.R.T.T. {self.role} ready. Buttons: A up, B down, C choose; hold C = back to the menu."
            + ("" if self.keys.eof else "  Keys: a b c, q = hold C, 1-9/0 = menu item."))
        while True:
            item = self.current
            self.stop_flag, self.from_peer = False, False
            if item:
                say(f"=== {item} {NAMES.get(item, '?')} ===")
            try:
                if item in NEEDS_MOTORS and not self.is_base and not self.hw_ok:
                    self.show("NO MOTOR CONTROL", "pigpiod not running", "hold C = back")
                    self.wait_for("never")
                elif item in self.fns:
                    self.fns[item]()
            except Exception as e:
                for line in traceback.format_exc().splitlines():
                    say(line)
                self.show("ERROR", str(e), "hold C = back")
                self.stop_flag = False
                self.wait_for("never")
            finally:
                self.safe_stop()
            nxt = self.next_demo if self.next_demo is not None else 0
            self.next_demo = None
            if item in SHARED and not self.from_peer:
                self.inbox.clear()
                self.announce(0)
            self.current = nxt

    def menu(self):
        items = BASE_MENU if self.is_base else ROVER_MENU
        pos = min(self.menu_pos, len(items) - 1)
        last_beacon, last_draw, dirty = 0.0, 0.0, True
        while self.alive():
            if self.shutdown_requested and not self.is_base:
                self.shutdown_pi()
                return
            if self.info_requested and not self.is_base:
                self.info_requested = False
                self.report(R_INFO, "\n".join(info_lines()).encode()[:200])
            choice = None
            for ev in self.events():
                if ev == "A":
                    pos, dirty = (pos - 1) % len(items), True
                elif ev == "B":
                    pos, dirty = (pos + 1) % len(items), True
                elif ev == "C":
                    choice = items[pos]
                elif ev.isdigit() and (int(ev) or 10) in items:
                    choice = int(ev) or 10
                    pos = items.index(choice)
            if choice:
                self.menu_pos = pos
                if choice in SHARED:
                    self.show(f"{choice} {NAMES[choice]}", f"telling the {self.peer}...")
                    self.announce(choice)
                self.next_demo = choice
                return
            now = time.monotonic()
            if self.is_base and now - last_beacon >= BEACON_S:
                last_beacon = now
                self.beacon_seq = (self.beacon_seq + 1) & 0xFF
                self.rsend(struct.pack(BEACON_FMT, MSG_BEACON, 0, self.beacon_seq), retries=1)
            self.rx(0.1, ack=True)
            if dirty or now - last_draw > 1.0:
                if dirty:
                    say(f"menu: {items[pos]} {NAMES[items[pos]]}   (C = go)")
                self.show(f"{self.role.upper()}  {'link OK' if self.link_ok() else 'no link'}",
                          f"{items[pos]} {NAMES[items[pos]]}", "A up  B down  C go")
                dirty, last_draw = False, now

    # =============================================================================================
    # DC1: delivery rate (TEST / OK / RESULT)
    # =============================================================================================
    def dc1_base(self):
        rounds = DC1_MESSAGES // 2
        result = None
        while self.alive():
            self.show("DC1 DELIVERY", result or "rover in place?", "C start  hold C back")
            say(f"DC1: put the rover at the test distance, then press C to send the {DC1_MESSAGES} messages.")
            if not self.wait_for("C"):
                return
            result = self._dc1_run(rounds)

    def _dc1_run(self, rounds):
        log = EventLog(log_file("demo1_base"))
        results_seen, test_ok, last = set(), set(), {"rssi": None}

        def handle(p):
            pkt = parse(p)
            if pkt is None:
                return None
            rssi = self.radio.last_rssi
            last["rssi"] = rssi
            snr = getattr(self.radio, "last_snr", None)
            if pkt["type"] == MSG_RESULT:
                seq = pkt["seq"]
                log("RX_DUP" if seq in results_seen else "RX", "RESULT", seq, pkt["attempt"], rssi, snr,
                    f"lat={pkt['lat']:.6f} lon={pkt['lon']:.6f} pH={pkt['ph']}")
                results_seen.add(seq)
                time.sleep(REPLY_DELAY)
                self.tx(pack_ok(MSG_RESULT, seq))
                log("TX", "OK-RESULT", seq)
            elif pkt["type"] == MSG_OK and pkt["of"] == MSG_TEST:
                log("RX_DUP" if pkt["seq"] in test_ok else "RX", "OK-TEST", pkt["seq"], "", rssi, snr)
                test_ok.add(pkt["seq"])
            return pkt

        say(f"DC1 base log: {log.path}")
        log("START", note=f"rounds={rounds} messages={2 * rounds} sf={SPREADING_FACTOR} max_tries={MAX_TRIES}")
        t0 = time.time()
        for i in range(1, rounds + 1):
            if not self.alive():
                break
            got = False
            for attempt in range(1, MAX_TRIES + 1):
                self.tx(pack_test(i, attempt))
                log("TX", "TEST", i, attempt)
                end = time.time() + self.wait
                while time.time() < end and not got and self.alive():
                    p = handle(self.rx(end - time.time()))
                    if p and ((p["type"] == MSG_OK and p["of"] == MSG_TEST and p["seq"] == i)
                              or (p["type"] == MSG_RESULT and p["seq"] == i)):
                        got = True
                if got or not self.alive():
                    break
                time.sleep(random.uniform(0, self.wait / 2))
            if not got:
                log("GAVE_UP", "TEST", i, MAX_TRIES)
            end = time.time() + MAX_TRIES * (self.wait * 1.5) + 1.0
            while i not in results_seen and time.time() < end and self.alive():
                handle(self.rx(end - time.time()))
            if i not in results_seen:
                log("NO_RESULT", "RESULT", i)
            say(f"round {i:>3}/{rounds}   TEST {'OK' if i in test_ok else '--'}   "
                f"RESULT {'received' if i in results_seen else 'MISSING'}   RSSI {last['rssi']}")
            self.show(f"DC1 {i}/{rounds}", f"TEST ok {len(test_ok)} RES {len(results_seen)}",
                      f"RSSI {last['rssi']}")
        stopped = not self.alive()
        if stopped:
            log("STOPPED_EARLY")
        for _ in range(3):
            self.tx(pack_done(rounds))
            time.sleep(0.3)
        log("END", note=f"seconds={time.time() - t0:.1f}")
        # the rover answers DONE with what it received, so the rate can be shown right here
        summary, end = None, time.time() + 8.0
        self.show("DC1 finishing", "asking the rover", "what it received")
        while summary is None and time.time() < end and self.alive():
            p = self.rx(0.3, ack=True)
            if p and p[0] == MSG_REPORT and len(p) >= 4 and p[1] == R_DC1:
                n = struct.unpack("<H", p[2:4])[0]
                k = (n + 7) // 8
                summary = (unbits(p[4:4 + k], n), unbits(p[4 + k:4 + 2 * k], n))
            elif p:
                handle(p)
        script = set(range(1, rounds + 1))
        got_r = len(results_seen & script)
        if summary is None:
            say(f"DC1: no summary from the rover. RESULTs received here: {got_r}/{rounds}. "
                f"Copy the rover's log here and run: python3 dirtt.py report1 {log.path} ROVER_LOG")
            return f"RES {got_r}/{rounds} TEST ?"
        tests_rx, results_ok = summary
        delivered = len(tests_rx & script) + got_r
        pct = 100.0 * delivered / (2 * rounds)
        verdict = "PASS" if pct >= DC1_PASS_PCT and not stopped else ("STOPPED" if stopped else "FAIL")
        log("ROVER_SUMMARY", note=f"tests_received={len(tests_rx & script)} results_confirmed={len(results_ok & script)}")
        lines = [
            "D.I.R.T.T. Data & Control requirement 1: LoRa delivery test",
            f"Base log: {os.path.basename(log.path)}",
            f"TEST   (base -> rover): {len(tests_rx & script)}/{rounds} delivered (rover's count), "
            f"{len(test_ok)} confirmed by OK",
            f"RESULT (rover -> base): {got_r}/{rounds} delivered, {len(results_ok & script)} confirmed by OK",
            f"DELIVERY RATE: {delivered}/{2 * rounds} = {pct:.1f} %   (requirement >= {DC1_PASS_PCT:g} %)   {verdict}",
            "For the full table (tries, signal), copy the rover's log here and run report1.",
        ]
        missing = sorted(script - tests_rx)
        if missing:
            lines.append(f"TESTs never received: {missing}")
        missing = sorted(script - results_seen)
        if missing:
            lines.append(f"RESULTs never received: {missing}")
        with open(os.path.splitext(log.path)[0] + "_summary.txt", "w") as f:
            f.write("\n".join(lines) + "\n")
        for line in lines:
            say(line)
        log.close()
        return f"{delivered}/{2 * rounds} {pct:.0f}% {verdict}"

    def dc1_rover(self):
        real = self.dc_sensor_ok()
        run = None

        def new_run():
            r = {"log": EventLog(log_file("demo1_rover")), "tests": set(), "done_seqs": set(),
                 "ok": set(), "pending": None, "done": False, "rssi": None}
            say(f"DC1 rover log: {r['log'].path}")
            return r

        def handle(p):
            nonlocal run
            pkt = parse(p)
            if pkt is None:
                return
            if pkt["type"] == MSG_TEST and (run is None or run["done"]):
                run = new_run()
            if run is None:
                return
            log = run["log"]
            rssi = self.radio.last_rssi
            snr = getattr(self.radio, "last_snr", None)
            run["rssi"] = rssi
            if pkt["type"] == MSG_TEST:
                seq = pkt["seq"]
                log("RX_DUP" if seq in run["tests"] else "RX", "TEST", seq, pkt["attempt"], rssi, snr)
                run["tests"].add(seq)
                time.sleep(REPLY_DELAY)
                self.tx(pack_ok(MSG_TEST, seq))
                log("TX", "OK-TEST", seq)
                if seq not in run["done_seqs"]:
                    run["pending"] = seq               # a newer TEST means the base has moved on
            elif pkt["type"] == MSG_OK and pkt["of"] == MSG_RESULT:
                log("RX_DUP" if pkt["seq"] in run["ok"] else "RX", "OK-RESULT", pkt["seq"], "", rssi, snr)
                run["ok"].add(pkt["seq"])
            elif pkt["type"] == MSG_DONE and not run["done"]:
                log("RX", "DONE", "", "", rssi, snr, f"rounds={pkt['count']}")
                run["done"] = True
                n = pkt["count"]
                k = struct.pack("<H", n) + bits(run["tests"], n) + bits(run["ok"], n)
                log("END", note=f"tests={len(run['tests'])} results_confirmed={len(run['ok'])}")
                ok = self.report(R_DC1, k)
                say(f"DC1 done. TEST received: {len(run['tests'])}   RESULT confirmed: "
                    f"{len(run['ok'])}/{len(run['done_seqs'])}   summary to base: {'sent' if ok else 'NOT sent'}")
                say(f"Rover log: {log.path}")

        def send_result(seq):
            data = self.make_result(seq - 1, real)
            for attempt in range(1, MAX_TRIES + 1):
                self.tx(pack_result(seq, attempt, data))
                run["log"]("TX", "RESULT", seq, attempt)
                end = time.time() + self.wait
                while time.time() < end and self.alive():
                    handle(self.rx(end - time.time()))
                    if seq in run["ok"]:
                        return True
                    if run["pending"] != seq or run["done"]:
                        return False                    # the base has moved on
                time.sleep(random.uniform(0, self.wait / 2))
            return False

        say("DC1 rover: waiting for the base's TESTs. You can carry the rover out now.")
        last_show = 0.0
        while self.alive():
            handle(self.rx(0.2))
            if run and not run["done"]:
                seq = run["pending"]
                if seq is not None and seq not in run["done_seqs"]:
                    ok = send_result(seq)
                    run["done_seqs"].add(seq)
                    run["log"]("CONFIRMED" if ok else "UNCONFIRMED", "RESULT", seq)
                    say(f"TEST {seq} received, RESULT {seq} {'confirmed' if ok else 'NOT confirmed'}   "
                        f"RSSI {run['rssi']}")
                    if run["pending"] == seq:
                        run["pending"] = None
            if time.time() - last_show > 0.5:
                last_show = time.time()
                if run is None:
                    self.show("DC1 ROVER", "waiting for base", "hold C = back")
                else:
                    self.show("DC1 DONE" if run["done"] else "DC1 ROVER", f"TEST rx {len(run['tests'])}",
                              f"RES ok {len(run['ok'])}/{len(run['done_seqs'])} {run['rssi']}")
        if run and not run["done"]:
            run["log"]("STOPPED_EARLY")

    def dc_sensor_ok(self):
        """Real soil values in DC RESULTs? Only if the sensor answers (DC_SENSOR = auto)."""
        if self.sim or DC_SENSOR == "fake":
            say("RESULT soil values: made up (DC_SENSOR / --sim)")
            return False
        try:
            self.sensor.read()
            say("RESULT soil values: real sensor")
            return True
        except Exception as e:
            say(f"RESULT soil values: made up (sensor not answering: {e})")
            return False

    def make_result(self, i, real, cols=DC3_COLS, spacing=DC3_SPACING_M):
        lat, lon, east, north = get_position(i, cols, spacing)
        r = {"rover_time": time.time(), "lat": lat, "lon": lon}
        vals = None
        if real:
            try:
                vals = self.sensor.read()
            except Exception as e:
                say(f"sensor read failed ({e}); made-up values for this one")
        r.update(vals or fake_soil(east, north))
        return r

    # =============================================================================================
    # DC2: dead link detected within 20 s
    # =============================================================================================
    def dc2_base(self):
        log = EventLog(log_file("demo2_base"))
        log("START", note=f"period={DC2_HB_PERIOD}")
        say(f"DC2 base: heartbeat every {DC2_HB_PERIOD:g} s. C = radio OFF / back ON. Log: {log.path}")
        seq, next_t, radio_on, off_at, result = 0, time.time(), True, None, ""
        while self.alive():
            for ev in self.events():
                if ev == "C":
                    radio_on = not radio_on
                    if radio_on:
                        log("RADIO_ON")
                        say("Radio ON: heartbeats resume")
                        next_t = time.time()
                    else:
                        off_at = time.time()
                        if hasattr(self.radio, "sleep"):
                            self.radio.sleep()              # LoRa chip off: it can't send anything
                        log("RADIO_OFF")
                        say(f"RADIO OFF at {datetime.now():%H:%M:%S.%f}"[:-3]
                            + ". Watch the rover's screen. C = back on.")
            now = time.time()
            if not radio_on:
                self.show("DC2 BASE", f"RADIO OFF {now - off_at:.0f} s", "C = radio on")
                time.sleep(0.05)
                continue
            if now >= next_t:
                seq += 1
                self.tx(pack_hb(seq))
                log("TX", "HEARTBEAT", seq)
                say(f"heartbeat {seq} sent")
                next_t = now + DC2_HB_PERIOD
            p = self.rx(0.05, ack=True)
            if p and p[0] == MSG_REPORT and len(p) >= 7 and p[1] == R_DC2:
                elapsed, misses = struct.unpack("<fB", p[2:7])
                verdict = "PASS" if elapsed <= DC2_LIMIT_S else "FAIL"
                result = f"rover {elapsed:.1f}s {verdict}"
                log("ROVER_REPORT", note=f"LINK LOST detected {elapsed:.2f} s after the last heartbeat; {verdict}")
                say(f"Rover reports: LINK LOST detected {elapsed:.1f} s after the last heartbeat "
                    f"(limit {DC2_LIMIT_S:g} s) -> {verdict}")
            self.show("DC2 BASE", f"HEARTBEAT ON #{seq}", result or "C = radio off")
        log("END")
        log.close()

    def dc2_rover(self):
        log = EventLog(log_file("demo2_rover"))
        log("START", note=f"period={DC2_HB_PERIOD} miss_limit={DC2_MISS_LIMIT} grace={DC2_GRACE_S} limit={DC2_LIMIT_S}")
        say(f"DC2 rover: LINK LOST after {DC2_MISS_LIMIT} missed heartbeats. Log: {log.path}")
        last_hb = last_seq = last_rssi = lost_at = elapsed = None
        misses, lost, last_show = 0, False, 0.0
        while self.alive():
            pkt = parse(self.rx(0.2))
            now = time.time()
            if pkt and pkt["type"] == MSG_HB:
                last_rssi = self.radio.last_rssi
                snr = getattr(self.radio, "last_snr", None)
                was_lost = lost
                if lost:
                    log("LINK_RESTORED", "HEARTBEAT", pkt["seq"], "", last_rssi, snr, f"down={now - lost_at:.1f}")
                    say(f"LINK RESTORED (was down {now - lost_at:.0f} s)")
                lost, misses, last_hb, last_seq = False, 0, now, pkt["seq"]
                log("RX", "HEARTBEAT", pkt["seq"], "", last_rssi, snr, f"base_clock={pkt['clock']}")
                say(f"heartbeat {pkt['seq']} received   RSSI {last_rssi}")
                if was_lost:
                    self.report(R_DC2, struct.pack("<fB", elapsed, DC2_MISS_LIMIT))
            if last_hb is not None and not lost:
                due = max(0, int((now - last_hb - DC2_GRACE_S) // DC2_HB_PERIOD))
                while misses < min(due, DC2_MISS_LIMIT):
                    misses += 1
                    log("MISSED", "HEARTBEAT", "", misses, note=f"{now - last_hb:.1f} s since last heartbeat")
                    say(f"missed heartbeat {misses}/{DC2_MISS_LIMIT} ({now - last_hb:.1f} s since the last)")
                if misses >= DC2_MISS_LIMIT:
                    lost, lost_at, elapsed = True, now, now - last_hb
                    verdict = "PASS" if elapsed <= DC2_LIMIT_S else "FAIL"
                    log("LINK_LOST", "", last_seq, "",
                        note=f"elapsed={elapsed:.2f} s since last heartbeat; limit {DC2_LIMIT_S:g} s; {verdict}")
                    say("=" * 60)
                    say(f"LINK LOST: detected {elapsed:.1f} s after the last heartbeat "
                        f"(limit {DC2_LIMIT_S:g} s) -> {verdict}")
                    say("=" * 60)
            if now - last_show > 0.5:
                last_show = now
                if last_hb is None:
                    self.show("DC2 ROVER", "WAITING FOR BASE", "hold C = back")
                elif lost:
                    self.show("LINK LOST", f"after {elapsed:.1f} s", f"down {now - lost_at:.0f} s")
                else:
                    self.show("LINK OK", f"HB #{last_seq} {last_rssi} dBm", f"missed {misses}/{DC2_MISS_LIMIT}")
        log("END")
        log.close()

    # =============================================================================================
    # DC3: results logged to CSV with time + GPS, heat map
    # =============================================================================================
    def dc3_base(self):
        result = None
        while self.alive():
            self.show("DC3 RESULTS", result or f"C = start {DC3_POINTS}", "hold C = back")
            say(f"DC3: press C to have the rover send {DC3_POINTS} results.")
            if not self.wait_for("C"):
                return
            run_dir = os.path.join(LOG_DIR, f"demo3_{datetime.now():%Y%m%d_%H%M%S}")
            args = struct.pack(DC3_START_FMT, DC3_POINTS, int(round(DC3_INTERVAL_S * 10)), DC3_COLS,
                               int(DC3_SPACING_M))
            self.show("DC3 RESULTS", "starting the rover")
            if not self.dcmd(DC3, C_START, args):
                say("DC3: the rover didn't answer. Is it on, in range, and in DC3?")
                result = "rover didn't answer"
                continue
            result = self._dc3_run(run_dir)

    def _dc3_run(self, run_dir):
        os.makedirs(run_dir, exist_ok=True)
        log = EventLog(os.path.join(run_dir, "rx_log.csv"))
        results_path = os.path.join(run_dir, "results.csv")
        with open(results_path, "w", newline="") as f:
            csv.writer(f).writerow(DC3_FIELDS)
        maps = MapWorker(run_dir, log)
        maps.start()
        seen, row, done_at = set(), 0, None
        log("START")
        say(f"DC3 base. Results folder: {run_dir}")
        self.show("DC3 BASE", "waiting for results", "hold C = stop")
        while self.alive() and (done_at is None or time.time() - done_at < 3.0):
            p = self.rx(0.3)
            pkt = parse(p)
            if pkt is None:
                continue
            rssi = self.radio.last_rssi
            snr = getattr(self.radio, "last_snr", None)
            if pkt["type"] == MSG_RESULT:
                seq = pkt["seq"]
                log("RX_DUP" if seq in seen else "RX", "RESULT", seq, pkt["attempt"], rssi, snr)
                if seq not in seen:
                    row += 1
                    with open(results_path, "a", newline="") as f:       # save first...
                        csv.writer(f).writerow([
                            row, datetime.now().isoformat(timespec="seconds"),
                            datetime.fromtimestamp(pkt["rover_time"]).isoformat(timespec="seconds"),
                            seq, f"{pkt['lat']:.6f}", f"{pkt['lon']:.6f}", pkt["moisture_pct"],
                            pkt["temp_c"], pkt["ec_uScm"], pkt["ph"], rssi])
                        f.flush()
                        os.fsync(f.fileno())
                    seen.add(seq)
                    log("LOGGED", "RESULT", seq, note=f"row={row}")
                    say(f"row {row}: result {seq}  {pkt['lat']:.6f}, {pkt['lon']:.6f}  pH {pkt['ph']}  "
                        f"moist {pkt['moisture_pct']}%  EC {pkt['ec_uScm']}  {pkt['temp_c']} C  RSSI {rssi}")
                    maps.request()
                time.sleep(REPLY_DELAY)
                self.tx(pack_ok(MSG_RESULT, seq))                            # ...then acknowledge
                log("TX", "OK-RESULT", seq)
                self.show("DC3 BASE", f"logged {row} results", f"last #{seq} {rssi} dBm")
            elif pkt["type"] == MSG_DONE:
                log("RX", "DONE", "", "", rssi, snr, f"rover_sent={pkt['count']}")
                if done_at is None:
                    say(f"Rover finished ({pkt['count']} results scripted).")
                    done_at = time.time()
        if not self.alive():
            log("STOPPED_EARLY")
        say("Drawing the final heat map...")
        self.show("DC3 BASE", f"logged {row} results", "drawing the map...")
        maps.request()
        time.sleep(0.2)
        maps.idle.wait(120)
        log("END", note=f"logged={row}")
        log.close()
        lines, ok, pct = dc3_check(run_dir)
        with open(os.path.join(run_dir, "check.txt"), "w") as f:
            f.write("\n".join(lines) + "\n")
        for line in lines:
            say(line)
        return f"{row} logged {pct:.0f}% {'PASS' if ok else 'FAIL'}"

    def dc3_rover(self):
        real = None
        while self.alive():
            self.show("DC3 ROVER", "waiting for base", "C = start here")
            say("DC3 rover: waiting for the base's start (or press C here).")
            cfg = None
            while self.alive() and cfg is None:
                if "C" in self.events():
                    cfg = (DC3_POINTS, DC3_INTERVAL_S, DC3_COLS, DC3_SPACING_M)
                c = self.new_dcmd(self.rx(0.1, ack=True))
                if c and c[0] == C_START and len(c[1]) >= struct.calcsize(DC3_START_FMT):
                    n, tenths, cols, spacing = struct.unpack(DC3_START_FMT, c[1][:struct.calcsize(DC3_START_FMT)])
                    cfg = (n, tenths / 10.0, cols, float(spacing))
            if cfg is None:
                return
            if real is None:
                real = self.dc_sensor_ok()
            self._dc3_send(*cfg, real)

    def _dc3_send(self, points, interval, cols, spacing, real):
        log = EventLog(log_file("demo3_rover"))
        backup = os.path.splitext(log.path)[0] + "_sent.csv"     # the rover's own copy of every result
        results, confirmed = {}, set()

        def send(seq):
            for attempt in range(1, MAX_TRIES + 1):
                self.tx(pack_result(seq, attempt, results[seq]))
                log("TX", "RESULT", seq, attempt)
                end = time.time() + self.wait
                while time.time() < end and self.alive():
                    p = parse(self.rx(end - time.time()))
                    if p and p["type"] == MSG_OK and p["of"] == MSG_RESULT:
                        log("RX", "OK-RESULT", p["seq"], "", self.radio.last_rssi, getattr(self.radio, "last_snr", None))
                        confirmed.add(p["seq"])
                        if p["seq"] == seq:
                            return True
                if not self.alive():
                    return False
                time.sleep(random.uniform(0, self.wait / 2))
            log("GAVE_UP", "RESULT", seq, MAX_TRIES)
            return False

        say(f"DC3 rover: {points} results, one every {interval:g} s. Log: {log.path}")
        log("START", note=f"points={points} sensor={'real' if real else 'fake'}")
        with open(backup, "w", newline="") as f:
            csv.writer(f).writerow(["seq", "rover_time", "latitude", "longitude", "moisture_pct",
                                    "temp_c", "ec_uScm", "ph"])
        for seq in range(1, points + 1):
            if not self.alive():
                break
            t0 = time.time()
            r = results[seq] = self.make_result(seq - 1, real, cols, spacing)
            with open(backup, "a", newline="") as f:
                csv.writer(f).writerow([seq, datetime.fromtimestamp(r["rover_time"]).isoformat(timespec="seconds"),
                                        f"{r['lat']:.6f}", f"{r['lon']:.6f}", r["moisture_pct"],
                                        r["temp_c"], r["ec_uScm"], r["ph"]])
            ok = send(seq)
            say(f"result {seq}/{points} {'confirmed' if ok else 'NOT confirmed (will retry)'}   "
                f"pH {r['ph']}  RSSI {self.radio.last_rssi}")
            self.show("DC3 ROVER", f"sent {seq}/{points}", f"confirmed {len(confirmed)}")
            while self.alive() and time.time() - t0 < interval:
                self.rx(min(0.2, max(0.01, interval - (time.time() - t0))))
        for _ in range(3):                                        # second chances
            for seq in sorted(set(results) - confirmed):
                if self.alive() and send(seq):
                    say(f"result {seq} confirmed on a later try")
        if not self.alive():
            log("STOPPED_EARLY")
        for _ in range(3):
            self.tx(pack_done(points))
            time.sleep(0.3)
        n_ok = len(confirmed & set(results))
        log("END", note=f"sent={len(results)} confirmed={n_ok}")
        log.close()
        say(f"DC3 done: {n_ok}/{len(results)} results confirmed by the base. Backup copy: {backup}")
        self.show("DC3 DONE", f"confirmed {n_ok}/{len(results)}", "C = again")
        time.sleep(1.0)

    # =============================================================================================
    # SOIL: timed probe cycle (4) and rock stop (5)
    # =============================================================================================
    def soil_base(self, rock):
        item = ROCK if rock else SOIL
        name = "rock_stop" if rock else "soil_cycle"
        table = CsvTable(log_file(name), ROCK_FIELDS if rock else SOIL_FIELDS)
        trial, running, t_start, last, passes = 0, False, 0.0, "", 0
        phase = ""
        if rock:
            say(f"ROCK STOP: put something solid under the probe, then C. {ROCK_TRIALS} trials must pass. "
                f"A = raise the probe. Results: {table.path}")
        else:
            say(f"PROBE CYCLE: rover over soil, then C. Write the meter's readings into {table.path} "
                f"afterwards and run: python3 dirtt.py soil-report {table.path}")
        while self.alive():
            for ev in self.events():
                if ev == "C" and not running:
                    trial += 1
                    self.show(f"{'ROCK' if rock else 'SOIL'} trial {trial}", "starting...")
                    if self.dcmd(item, C_TRIAL, struct.pack("<H", trial)):
                        running, t_start, phase = True, time.monotonic(), "starting"
                        say(f"trial {trial}: started")
                    else:
                        trial -= 1
                        last = "rover didn't answer"
                        say("the rover didn't answer the start; try C again")
                elif ev == "C" and running:
                    self.dcmd(item, C_ABORT)
                    say(f"trial {trial}: STOP sent (the probe stays where it is; A raises it)")
                elif ev == "A":
                    if self.dcmd(item, C_RAISE):
                        say("raising the probe")
                        last = "raising the probe"
            p = self.rx(0.1, ack=True)
            if p and p[0] == MSG_REPORT and len(p) >= 2:
                kind, body = p[1], p[2:]
                if kind == R_PHASE and len(body) >= struct.calcsize(PHASE_FMT):
                    t, ph, el = struct.unpack(PHASE_FMT, body[:struct.calcsize(PHASE_FMT)])
                    phase = PHASE_SHORT.get(ph, str(ph))
                elif kind == R_SOIL and not rock and len(body) >= struct.calcsize(SOIL_FMT):
                    f = struct.unpack(SOIL_FMT, body[:struct.calcsize(SOIL_FMT)])
                    running = False
                    last = self._soil_row(table, f)
                elif kind == R_ROCK and rock and len(body) >= struct.calcsize(ROCK_FMT):
                    f = struct.unpack(ROCK_FMT, body[:struct.calcsize(ROCK_FMT)])
                    running = False
                    last, ok = self._rock_row(table, f)
                    passes += ok
                    say(f"rock stop: {passes} passed so far (need {ROCK_TRIALS} of {ROCK_TRIALS})")
            if running and time.monotonic() - t_start > CYCLE_LIMIT_S + 120:
                running, last = False, "no result from rover"
            title = f"{'ROCK' if rock else 'SOIL'} trial {trial}" + (f" ({passes}/{ROCK_TRIALS} ok)" if rock else "")
            if running:
                self.show(title, f"{phase} {time.monotonic() - t_start:.0f}s", "C = STOP")
            else:
                self.show(title, last or "C = start a trial", "A raise  hold C back")

    def _soil_row(self, table, f):
        trial, out, total, down, read, up, n, moist, temp, ec, ph = f
        ok_time = total <= CYCLE_LIMIT_S
        complete = out == OUT_OK and n > 0
        row = {"trial": trial, "time": datetime.now().isoformat(timespec="seconds"),
               "outcome": OUT_NAMES.get(out, out), "total_s": f"{total:.1f}", "down_s": f"{down:.1f}",
               "settle_read_s": f"{read:.1f}", "up_s": f"{up:.1f}", "within_10_min": "yes" if ok_time else "NO",
               "readings": n}
        if complete:
            row.update(moisture_pct=f"{moist:.1f}", temp_c=f"{temp:.1f}", ec_uScm=f"{ec:.0f}", ph=f"{ph:.2f}")
        table.add(row)
        if complete:
            say(f"trial {trial}: {total:.0f} s ({'within' if ok_time else 'OVER'} 10 min). pH {ph:.2f}  "
                f"moisture {moist:.1f}%  EC {ec:.0f}  temp {temp:.1f} C  ({n} readings averaged)")
            say("  -> take the meter's readings at the same spot and type them into the CSV")
            return f"{total:.0f}s pH{ph:.1f} {'OK' if ok_time else 'SLOW'}"
        say(f"trial {trial}: {OUT_NAMES.get(out, out)} after {total:.0f} s")
        return f"{OUT_NAMES.get(out, out)}"

    def _rock_row(self, table, f):
        trial, out, latency, travel, peak, retract = f
        ok = out == OUT_BLOCKED and travel <= ROCK_TRAVEL_LIMIT_MM    # BLOCKED = also fully raised
        table.add({"trial": trial, "time": datetime.now().isoformat(timespec="seconds"),
                   "outcome": OUT_NAMES.get(out, out),
                   "detect_to_stop_s": f"{latency:.2f}" if out == OUT_BLOCKED else "",
                   "travel_after_detect_mm": f"{travel:.1f}" if out == OUT_BLOCKED else "",
                   "peak_tilt_deg": f"{peak:.2f}", "retract_s": f"{retract:.1f}",
                   "pass": "PASS" if ok else "FAIL"})
        if out == OUT_BLOCKED:
            say(f"trial {trial}: STOPPED on the obstacle. {latency:.2f} s from detection to stop = about "
                f"{travel:.1f} mm of travel (limit {ROCK_TRAVEL_LIMIT_MM:g}). Peak tilt {peak:.2f} deg. "
                f"Raised for {retract:.0f} s.  {'PASS' if ok else 'FAIL'}")
            say("  -> measure the real travel past contact with a ruler and add it to the CSV")
            return f"stop {travel:.0f}mm {'PASS' if ok else 'FAIL'}", ok
        say(f"trial {trial}: {OUT_NAMES.get(out, out)} (peak tilt {peak:.2f} deg). FAIL")
        return f"{OUT_NAMES.get(out, out)} FAIL", False

    def soil_rover(self, rock):
        q = queue.Queue()
        job = None
        trial_local = 0
        status = "waiting for base"

        def start(fn, *a):
            nonlocal job
            if job is not None and job.is_alive():
                say("busy: the last trial is still running")
                return
            self.rv.abort.clear()
            job = threading.Thread(target=fn, args=a, daemon=True)
            job.start()

        say(f"{'ROCK STOP' if rock else 'PROBE CYCLE'} rover: waiting for the base (C here starts a trial too).")
        try:
            while self.alive():
                for ev in self.events():
                    if ev == "C":
                        trial_local += 1
                        start(self._rock_trial if rock else self._probe_trial, trial_local, q)
                    elif ev == "A":
                        start(self._raise_job, q)
                c = self.new_dcmd(self.rx(0.1, ack=True))
                if c:
                    cmd, args = c
                    if cmd == C_TRIAL and len(args) >= 2:
                        trial_local = struct.unpack("<H", args[:2])[0]
                        start(self._rock_trial if rock else self._probe_trial, trial_local, q)
                    elif cmd == C_ABORT:
                        self.rv.abort.set()
                        self.rv.act.actuator(0)
                    elif cmd == C_RAISE:
                        start(self._raise_job, q)
                while not q.empty():
                    kind, payload, text = q.get()
                    status = text
                    if kind == R_PHASE:
                        self.tx(struct.pack(REPORT_FMT, MSG_REPORT, kind) + payload)   # best effort
                    elif kind is not None:
                        if not self.report(kind, payload):
                            say("result NOT acknowledged by the base (it is in the rover's log)")
                busy = job is not None and job.is_alive()
                self.show(f"{'ROCK' if rock else 'SOIL'} ROVER", status, "running" if busy else "hold C = back")
        finally:
            self.rv.abort.set()
            if job is not None:
                job.join(2.0)
            self.rv.act.actuator(0)

    def _phase(self, q, trial, ph, t0):
        q.put((R_PHASE, struct.pack(PHASE_FMT, trial, ph, time.monotonic() - t0), PHASE_SHORT[ph]))
        say(f"trial {trial}: {PHASE_SHORT[ph]}")

    def _run_for(self, seconds):
        return not self.rv.abort.wait(seconds)

    def _probe_trial(self, trial, q):
        """Full cycle, timed: down (tilt-guarded), settle, read, average, up."""
        rv, t0 = self.rv, time.monotonic()
        nan = float("nan")
        down = read = up = 0.0
        readings = []

        def done(out):
            last = readings[-R.AVG_LAST:]
            avg = {k: (sum(r[k] for r in last) / len(last) if last else nan)
                   for k in ("moisture_pct", "temp_c", "ec_uScm", "ph")}
            total = time.monotonic() - t0
            q.put((R_SOIL, struct.pack(SOIL_FMT, trial, out, total, down, read, up, len(last),
                                       avg["moisture_pct"], avg["temp_c"], avg["ec_uScm"], avg["ph"]),
                   f"t{trial} {OUT_NAMES[out]} {total:.0f}s"))
            say(f"trial {trial}: {OUT_NAMES[out]}, {total:.1f} s total "
                f"(down {down:.1f}, settle+read {read:.1f}, up {up:.1f})")

        if R.TILT_REQUIRED and rv.imu is None:
            return done(OUT_NO_TILT)
        try:
            self._phase(q, trial, 1, t0)
            outcome = rv._extend_with_tilt_guard(trial, 0)
            rv.act.actuator(0)
            down = time.monotonic() - t0
            if outcome == "stopped":
                return done(OUT_ABORTED)
            if outcome in ("blocked", "imu"):
                self._phase(q, trial, 3, t0)
                t_up = time.monotonic()
                rv.act.actuator(-1)
                self._run_for(R.RETRACT_S)
                rv.act.actuator(0)
                up = time.monotonic() - t_up
                return done(OUT_BLOCKED if outcome == "blocked" else OUT_NO_TILT)
            self._phase(q, trial, 2, t0)
            t_read = time.monotonic()
            if not self._run_for(R.SETTLE_S):
                return done(OUT_ABORTED)
            n = max(1, int(R.READ_S / R.READ_INTERVAL_S))
            for i in range(n):
                try:
                    readings.append(self.sensor.read())
                except Exception as e:
                    say(f"  sensor read {i + 1}/{n} failed: {e}")
                if not self._run_for(R.READ_INTERVAL_S):
                    read = time.monotonic() - t_read
                    return done(OUT_ABORTED)
            read = time.monotonic() - t_read
            self._phase(q, trial, 3, t0)
            t_up = time.monotonic()
            rv.act.actuator(-1)
            if not self._run_for(R.RETRACT_S):
                up = time.monotonic() - t_up
                return done(OUT_ABORTED)
            rv.act.actuator(0)
            up = time.monotonic() - t_up
            done(OUT_OK if len(readings[-R.AVG_LAST:]) >= R.MIN_GOOD else OUT_FAILED)
        finally:
            rv.act.actuator(0)

    def _rock_trial(self, trial, q):
        """Probe down onto something solid: it must stop (tilt guard) and then retract fully."""
        rv, t0 = self.rv, time.monotonic()
        if R.TILT_REQUIRED and rv.imu is None:
            q.put((R_ROCK, struct.pack(ROCK_FMT, trial, OUT_NO_TILT, 0, 0, 0, 0), "no tilt sensor"))
            return
        try:
            self._phase(q, trial, 4, t0)
            outcome = rv._extend_with_tilt_guard(trial, 9)      # --sim: x = 9 plays "hit a rock"
            rv.act.actuator(0)
            t_stop = time.monotonic()
            info = rv.last_extend or {}
            peak = info.get("peak", 0.0)
            if outcome == "stopped":
                q.put((R_ROCK, struct.pack(ROCK_FMT, trial, OUT_ABORTED, 0, 0, peak, 0), "stopped"))
                return
            latency = t_stop - info["over_since"] if outcome == "blocked" and "over_since" in info else 0.0
            travel = latency * ACT_SPEED_MM_S
            self._phase(q, trial, 3, t0)
            t_up = time.monotonic()
            rv.act.actuator(-1)
            raised = self._run_for(R.RETRACT_S)              # full run time = up to its limit switch
            rv.act.actuator(0)
            retract = time.monotonic() - t_up
            out = OUT_BLOCKED if outcome == "blocked" else (OUT_NO_TILT if outcome == "imu" else OUT_NOT_BLOCKED)
            if not raised:
                out = OUT_ABORTED
            q.put((R_ROCK, struct.pack(ROCK_FMT, trial, out, latency, travel, peak, retract),
                   f"t{trial} {OUT_NAMES[out]} {travel:.0f}mm"))
            say(f"trial {trial}: {OUT_NAMES[out]}; detect->stop {latency:.2f} s (~{travel:.1f} mm); "
                f"peak tilt {peak:.2f} deg; raised {retract:.1f} s")
        finally:
            rv.act.actuator(0)

    def _raise_job(self, q):
        q.put((None, b"", "raising probe"))
        self.rv.act.actuator(-1)
        self._run_for(R.RETRACT_S)
        self.rv.act.actuator(0)
        q.put((None, b"", "probe up"))

    # =============================================================================================
    # DRIVE: timed straight run
    # =============================================================================================
    def drive_base(self):
        table = CsvTable(log_file("drive_runs"), DRIVE_FIELDS)
        pct, run_no, running, t_go, t_mark, last_tx, last = RUN_PCT, 0, False, 0.0, None, 0.0, ""
        say(f"DRIVE RUN: rover at the start, pointing down a {COURSE_M:g} m course. A/B = speed. "
            f"C = GO; while running A = 'crossed the start line', C = 'crossed the finish' (stops). "
            f"Results: {table.path}")

        def stop_rover():
            for _ in range(3):
                self.tx(L.pack_drive(0, 0), broadcast=True)
                time.sleep(0.05)

        try:
            while self.alive():
                now = time.monotonic()
                for ev in self.events():
                    if not running:
                        if ev == "A":
                            pct = max(10, pct - 10)
                        elif ev == "B":
                            pct = min(RUN_PCT, pct + 10)
                        elif ev == "C":
                            run_no += 1
                            running, t_go, t_mark = True, now, None
                            say(f"run {run_no}: GO at {pct}%")
                    else:
                        if ev == "A" and t_mark is None:
                            t_mark = now
                            say(f"run {run_no}: start line at {now - t_go:.2f} s")
                        elif ev == "C":
                            running = False
                            stop_rover()
                            t0 = t_mark if t_mark is not None else t_go
                            secs = now - t0
                            speed = COURSE_M / secs if secs > 0 else 0.0
                            ok = speed >= SPEED_PASS_M_S
                            table.add({"run": run_no, "time": datetime.now().isoformat(timespec="seconds"),
                                       "throttle_pct": pct, "timed_from": "start line" if t_mark else "go",
                                       "seconds": f"{secs:.2f}", "course_m": COURSE_M,
                                       "speed_m_s": f"{speed:.2f}", "pass": "PASS" if ok else "FAIL"})
                            last = f"{speed:.2f} m/s {'PASS' if ok else 'FAIL'}"
                            say(f"run {run_no}: {COURSE_M:g} m in {secs:.2f} s = {speed:.2f} m/s "
                                f"(need {SPEED_PASS_M_S}) -> {'PASS' if ok else 'FAIL'}"
                                + ("" if t_mark else "  (timed from GO, so it includes speeding up)"))
                if running and now - t_go > RUN_MAX_S:
                    running = False
                    stop_rover()
                    last = "timed out, stopped"
                    say(f"run {run_no}: {RUN_MAX_S:g} s limit, stopped (no time recorded)")
                if running:
                    if now - last_tx >= 0.2:
                        self.tx(L.pack_drive(pct, 0), broadcast=True)
                        last_tx = now
                    self.show(f"DRIVE run {run_no} {pct}%", f"{now - (t_mark or t_go):.1f} s",
                              "A=start line C=finish")
                    time.sleep(0.02)
                else:
                    self.rx(0.1, ack=True)
                    self.show(f"DRIVE speed {pct}%", last or f"course {COURSE_M:g} m", "A- B+  C = GO")
        finally:
            stop_rover()

    def drive_rover(self):
        say("DRIVE RUN rover: drives while the base sends GO (stops 1 s after the last packet).")
        t = 0
        while self.alive():
            p = self.rx(0.1, ack=True)
            if p and p[0] == L.MSG_DRIVE and len(p) >= 3:
                t, s = struct.unpack("<bb", p[1:3])
                self.motors.drive(t, s, cap=RUN_PCT)
            moving = self.motors.moving()
            self.show("DRIVE ROVER", f"throttle {t}%" if moving else "stopped", "hold C = back")
            if not moving:
                t = 0
        self.motors.stop_now()

    # =============================================================================================
    # REMOTE CONTROL (base.py / rover.py)
    # =============================================================================================
    def remote_base(self):
        import base as B
        bs = B.Base(self.radio, self.display, B.DATA_DIR)

        def other(p):
            self.handle_control(p)
            if self.stop_flag:
                bs.stop_event.set()
        bs.on_other = other
        bs.write_page()
        radio_t = threading.Thread(target=bs.run, name="radio", daemon=True)
        radio_t.start()
        threading.Thread(target=bs.map_worker, name="map", daemon=True).start()
        say("REMOTE CONTROL: drive from the keyboard (tmux attach -t dirtt). Hold C on the base = back.")

        def finish():
            if not bs.stop_event.is_set():
                bs.stop()
                time.sleep(1.0)                    # let the STOP go out
                bs.stop_event.set()

        def watch():
            while not bs.stop_event.is_set():
                evs = []
                while True:
                    try:
                        evs.append(self.buttons.q.get_nowait())
                    except queue.Empty:
                        break
                if not self.keys.tty:
                    evs += self.keys.poll()
                if "HOLD" in evs:
                    self.stop_flag, self.from_peer = True, False
                    finish()
                elif "C" in evs:
                    bs.stop()
                time.sleep(0.05)
        threading.Thread(target=watch, daemon=True).start()
        try:
            if self.keys.tty:
                import curses
                self.keys.pause()
                QUIET[0] = True
                try:
                    curses.wrapper(B.ui, bs, f"http://{socket.gethostname()}.local:{WEB_PORT}/survey/")
                finally:
                    QUIET[0] = False
                    self.keys.resume()
                if not bs.stop_event.is_set():     # Esc in the keyboard screen
                    self.stop_flag, self.from_peer = True, False
            else:
                while not bs.stop_event.is_set():
                    time.sleep(0.1)
        finally:
            finish()
            radio_t.join(8.0)
            bs.stop_event.set()

    def remote_rover(self):
        rv = self.rv
        rv.stop_event.clear()

        def other(p):
            self.handle_control(p)
            if self.stop_flag:
                rv.stop_event.set()
        rv.on_other = other
        while self.inbox:                         # what made us join, e.g. the first heartbeat
            rv.dispatch(self.inbox.popleft())

        def watch():
            while not rv.stop_event.is_set():
                evs = []
                while True:
                    try:
                        evs.append(self.buttons.q.get_nowait())
                    except queue.Empty:
                        break
                evs += self.keys.poll()
                if "HOLD" in evs:
                    self.stop_flag, self.from_peer = True, False
                    rv.stop_event.set()
                time.sleep(0.05)
        threading.Thread(target=watch, daemon=True).start()
        say("REMOTE CONTROL rover: following the base's keyboard. Hold C here = back.")
        try:
            rv.run()
        finally:
            rv.stop_event.set()
            rv.stop_all()
            rv.on_other = None

    # =============================================================================================
    # INFO and SHUT DOWN
    # =============================================================================================
    def info(self):
        pages, idx, asked = [], 0, False

        def build(peer_lines=None):
            mine = info_lines()
            out = [(self.role.upper(), mine[i:i + 2]) for i in range(0, len(mine), 2)]
            if peer_lines:
                out += [(self.peer.upper(), peer_lines[i:i + 2]) for i in range(0, len(peer_lines), 2)]
            return out
        pages = build()
        for title, lines in pages:
            say(f"{title}: " + "  ".join(lines))
        while self.alive():
            if self.is_base and not asked:
                asked = True
                self.show("INFO", "asking the rover...")
                self.dcmd(INFO, C_INFO)
            for ev in self.events():
                if ev == "B":
                    idx += 1
                elif ev == "A":
                    idx -= 1
                elif ev == "C":
                    pages, asked = build(), False
            p = self.rx(0.1, ack=True)
            if p and p[0] == MSG_REPORT and len(p) >= 2 and p[1] == R_INFO:
                peer = p[2:].decode(errors="replace").split("\n")
                pages = build(peer)
                say(f"{self.peer.upper()}: " + "  ".join(peer))
            idx %= len(pages)
            title, lines = pages[idx]
            self.show(f"{title} {idx + 1}/{len(pages)} A/B C", *(lines + ["", ""])[:2])
            if self.info_requested and not self.is_base:
                self.info_requested = False
                self.report(R_INFO, "\n".join(info_lines()).encode()[:200])

    def confirm(self, what):
        self.show(what + "?", "C = yes", "hold C = no")
        say(f"{what}? C = yes, hold C = no")
        return self.wait_for("C")

    def off_rover(self):
        if self.is_base:
            if not self.confirm("SHUT DOWN ROVER"):
                return
            ok = self.dcmd(INFO, C_SHUTDOWN)
            say("rover is shutting down: unplug it after 20 s" if ok else "the rover didn't answer")
            self.show("ROVER", "shutting down" if ok else "didn't answer", "unplug after 20 s" if ok else "")
            time.sleep(3.0)
        else:
            if self.confirm("SHUT DOWN ROVER"):
                self.shutdown_pi()

    def off_self(self):
        if self.confirm(f"SHUT DOWN {self.role.upper()}"):
            self.shutdown_pi()

    def shutdown_pi(self):
        say("shutting down this Pi. Unplug it once the green light stops flashing (about 20 s).")
        self.show("SHUTTING DOWN", "unplug after 20 s")
        self.shutdown_hardware()
        if self.sim:
            say("(--sim: not really shutting down; exiting)")
            os._exit(0)
        subprocess.run(["sudo", "shutdown", "-h", "now"])
        time.sleep(30)


R = None                       # rover.py, imported on the rover only

DC3_FIELDS = ["row", "received_at", "rover_time", "seq", "latitude", "longitude",
              "moisture_pct", "temp_c", "ec_uScm", "ph", "rssi"]
SOIL_FIELDS = ["trial", "time", "outcome", "total_s", "down_s", "settle_read_s", "up_s", "within_10_min",
               "readings", "moisture_pct", "temp_c", "ec_uScm", "ph",
               "ref_moisture_pct", "ref_temp_c", "ref_ec_uScm", "ref_ph", "notes"]
ROCK_FIELDS = ["trial", "time", "outcome", "detect_to_stop_s", "travel_after_detect_mm", "peak_tilt_deg",
               "retract_s", "pass", "measured_travel_mm", "notes"]
DRIVE_FIELDS = ["run", "time", "throttle_pct", "timed_from", "seconds", "course_m", "speed_m_s", "pass",
                "notes"]


# =================================================================================================
# DC3 HEAT MAP (the team's demo3 code)
# =================================================================================================
VALUES = [("ph", "pH", "RdYlBu", "{:.1f}", 1.0),
          ("moisture_pct", "Moisture (%)", "Blues", "{:.1f}", 10.0),
          ("ec_uScm", "EC (µS/cm)", "viridis", "{:.0f}", 200.0),
          ("temp_c", "Temperature (°C)", "inferno", "{:.1f}", 2.0)]


def read_results(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def draw_heatmap(run_dir):
    """Redraw heatmap.png from results.csv, plus heatmap_points.csv = exactly what was plotted."""
    import numpy as np
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.patheffects as pe
    from matplotlib.ticker import MaxNLocator

    rows = read_results(os.path.join(run_dir, "results.csv"))
    if not rows:
        return 0
    lat0 = min(float(r["latitude"]) for r in rows)
    lon0 = min(float(r["longitude"]) for r in rows)
    pts = []
    for r in rows:
        e, n = to_east_north(float(r["latitude"]), float(r["longitude"]), (lat0, lon0))
        pts.append({"row": int(r["row"]), "seq": r["seq"], "e": e, "n": n,
                    **{k: float(r[k]) for k, *_ in VALUES}})
    xs = np.array([p["e"] for p in pts])
    ys = np.array([p["n"] for p in pts])
    span = max(xs.max() - xs.min(), ys.max() - ys.min(), 1.0)
    pad = max(10.0, 0.12 * span)
    x0, x1, y0, y1 = xs.min() - pad, xs.max() + pad, ys.min() - pad, ys.max() + pad

    fig, axes = plt.subplots(2, 2, figsize=(12, 9.5))
    for ax, (key, title, cmap, fmt, min_span) in zip(axes.flat, VALUES):
        v = np.array([p[key] for p in pts])
        lo, hi = float(v.min()), float(v.max())
        if hi - lo < min_span:                          # don't turn sensor noise into a rainbow
            mid = (lo + hi) / 2
            lo, hi = mid - min_span / 2, mid + min_span / 2
        if len(pts) >= 3:
            gx, gy = np.meshgrid(np.linspace(x0, x1, 120), np.linspace(y0, y1, 120))
            num = np.zeros_like(gx)
            den = np.zeros_like(gx)
            for p, val in zip(pts, v):                  # inverse-distance weighting
                w = 1.0 / ((gx - p["e"]) ** 2 + (gy - p["n"]) ** 2 + 1e-6)
                num += w * val
                den += w
            im = ax.contourf(gx, gy, np.clip(num / den, lo, hi), levels=np.linspace(lo, hi, 21), cmap=cmap)
        else:
            im = ax.scatter(xs, ys, c=v, cmap=cmap, vmin=lo, vmax=hi, s=400)
        ax.scatter(xs, ys, c="black", s=12)
        for p in pts:
            ax.annotate(f"#{p['row']}\n{fmt.format(p[key])}", (p["e"], p["n"]), xytext=(0, 5),
                        textcoords="offset points", ha="center", va="bottom", fontsize=7.5,
                        path_effects=[pe.withStroke(linewidth=2.5, foreground="white")])
        fig.colorbar(im, ax=ax, shrink=0.85, ticks=MaxNLocator(6))
        ax.set_title(title)
        ax.set_xlim(x0, x1)
        ax.set_ylim(y0, y1)
        ax.set_xlabel("m east")
        ax.set_ylabel("m north")
        ax.set_aspect("equal")
    fig.suptitle(f"D.I.R.T.T. demo 3: {len(pts)} results logged   (labels: #CSV row, value)   "
                 f"updated {datetime.now():%H:%M:%S}", fontsize=12)
    fig.tight_layout()
    tmp = os.path.join(run_dir, "heatmap.tmp.png")
    fig.savefig(tmp, dpi=110)
    plt.close(fig)
    os.replace(tmp, os.path.join(run_dir, "heatmap.png"))
    with open(os.path.join(run_dir, "heatmap_points.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["row", "seq", "m_east", "m_north"] + [k for k, *_ in VALUES])
        for p in pts:
            w.writerow([p["row"], p["seq"], f"{p['e']:.1f}", f"{p['n']:.1f}"] + [p[k] for k, *_ in VALUES])
    return len(pts)


class MapWorker(threading.Thread):
    """Redraws the map in the background so the radio never waits on matplotlib."""

    def __init__(self, run_dir, log):
        super().__init__(daemon=True)
        self.run_dir, self.log = run_dir, log
        self.wake, self.idle = threading.Event(), threading.Event()
        self.idle.set()

    def request(self):
        self.idle.clear()
        self.wake.set()

    def run(self):
        while True:
            self.wake.wait()
            self.wake.clear()
            try:
                n = draw_heatmap(self.run_dir)
                self.log("MAP", note=f"heatmap redrawn with {n} results")
            except Exception as e:
                say(f"heat map failed: {e}")
                self.log("MAP_FAILED", note=str(e))
            if not self.wake.is_set():
                self.idle.set()


def dc3_check(run_dir):
    """Received vs logged vs plotted. Returns (lines, ok, percent)."""
    rx_log = read_log(os.path.join(run_dir, "rx_log.csv"))
    rows = read_results(os.path.join(run_dir, "results.csv"))
    pts_path = os.path.join(run_dir, "heatmap_points.csv")
    plotted = {p["row"]: p for p in read_results(pts_path)} if os.path.exists(pts_path) else {}
    received = {r["seq"] for r in rx_log if r["event"] in ("RX", "RX_DUP") and r["msg"] == "RESULT"}
    logged = {r["seq"] for r in rows}
    complete = [r for r in rows if r["received_at"] and r["latitude"] and r["longitude"]]
    pct = 100.0 * len(logged & received) / len(received) if received else 0.0
    out = ["D.I.R.T.T. Data & Control requirement 3: results logged to CSV with time and GPS",
           f"Folder: {run_dir}", "",
           f"{'Row':>3} {'Seq':>3}  {'Received at':<20}{'Latitude':>11}{'Longitude':>12}"
           f"{'pH':>5}{'Moist%':>7}{'EC':>6}{'Temp':>6}  On heatmap"]
    mismatches = 0
    for r in rows:
        p = plotted.get(r["row"])
        same = p is not None and all(abs(float(p[k]) - float(r[k])) < 1e-6 for k, *_ in VALUES)
        mismatches += not same
        out.append(f"{r['row']:>3} {r['seq']:>3}  {r['received_at']:<20}{r['latitude']:>11}{r['longitude']:>12}"
                   f"{r['ph']:>5}{r['moisture_pct']:>7}{r['ec_uScm']:>6}{r['temp_c']:>6}  "
                   f"{'yes, #' + r['row'] + ' same values' if same else 'MISSING / DIFFERENT'}")
    ok = bool(received) and pct >= DC3_PASS_PCT and len(complete) == len(rows) and mismatches == 0
    out += ["",
            f"Results received by the base (rx_log.csv):  {len(received)}",
            f"Results logged in results.csv:              {len(logged & received)}",
            f"  ...with time AND GPS position:            {len(complete)}",
            f"Rows on the heat map with matching values:  {len(rows) - mismatches}/{len(rows)}",
            "",
            f"LOGGED: {pct:.1f} % of received results   (requirement >= {DC3_PASS_PCT:g} %)   "
            f"{'PASS' if ok else 'FAIL'}",
            "Note: GPS positions are simulated until the GPS module is installed (Design II)."]
    return out, ok, pct


# =================================================================================================
# BASE WEB PAGE (http://<base>.local:8080)
# =================================================================================================
class Web:
    def __init__(self, app):
        self.app = app

    def start(self):
        survey = os.path.join(HOME, "soil", "base_web")
        os.makedirs(survey, exist_ok=True)
        link = os.path.join(LOG_DIR, "survey")
        if not os.path.lexists(link):
            try:
                os.symlink(survey, link)
            except OSError:
                pass

        class Handler(http.server.SimpleHTTPRequestHandler):
            def end_headers(self):
                self.send_header("Cache-Control", "no-store")
                super().end_headers()

            def log_message(self, *a):
                pass
        try:
            srv = http.server.ThreadingHTTPServer(("0.0.0.0", WEB_PORT),
                                                  functools.partial(Handler, directory=LOG_DIR))
        except OSError as e:
            say(f"web page off: port {WEB_PORT} busy ({e}). Is base.py still running?")
            return
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        threading.Thread(target=self._writer, daemon=True).start()
        say(f"web page: http://{socket.gethostname()}.local:{WEB_PORT}")

    @staticmethod
    def newest(pattern):
        files = sorted(glob.glob(os.path.join(LOG_DIR, pattern)), key=os.path.getmtime)
        return os.path.relpath(files[-1], LOG_DIR) if files else None

    def _writer(self):
        import html
        while True:
            try:
                a = self.app
                links = []
                for label, pat in (("DC1 summary", "demo1_base_*_summary.txt"), ("DC1 log", "demo1_base_*[0-9].csv"),
                                   ("DC2 log", "demo2_base_*.csv"), ("DC3 results", "demo3_*/results.csv"),
                                   ("DC3 check", "demo3_*/check.txt"), ("Probe cycle", "soil_cycle_*.csv"),
                                   ("Rock stop", "rock_stop_*.csv"), ("Drive runs", "drive_runs_*.csv")):
                    f = self.newest(pat)
                    if f:
                        links.append(f'<li><a href="{html.escape(f)}">{label}</a> ({html.escape(f)})</li>')
                hm = self.newest("demo3_*/heatmap.png")
                img = f'<h2>Latest DC3 heat map</h2><img src="{html.escape(hm)}?t={int(time.time())}">' if hm else ""
                heard = ("never" if a.peer_heard is None else f"{time.monotonic() - a.peer_heard:.0f} s ago")
                with _say_lock:
                    recent = "\n".join(RECENT)
                page = f"""<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="5"><title>D.I.R.T.T. demos</title>
<style>body{{font-family:sans-serif;margin:16px;background:#f5f1e8;color:#1e1b16}}
img{{max-width:100%;background:#fff}}pre{{background:#fff;padding:8px;overflow-x:auto}}</style></head><body>
<h1>D.I.R.T.T. base: {html.escape(NAMES.get(a.current, '?'))}</h1>
<p>Rover last heard: {heard}. Updates every 5 s.</p>
<h2>Latest results</h2><ul>{''.join(links) or '<li>none yet</li>'}
<li><a href="survey/">Remote-control survey map</a></li><li><a href="./">All files</a> (folder list below the page)</li></ul>
{img}<h2>Log</h2><pre>{html.escape(recent)}</pre></body></html>"""
                tmp = os.path.join(LOG_DIR, ".index.tmp")
                with open(tmp, "w") as f:
                    f.write(page)
                os.replace(tmp, os.path.join(LOG_DIR, "index.html"))
            except Exception:
                pass
            time.sleep(3)


# =================================================================================================
# REPORTS FROM THE LOGS (the team's demo1 / demo2 report code)
# =================================================================================================
def run_report1(args):
    base, rover = read_log(args.base_log), read_log(args.rover_log)
    start = next((r for r in base if r["event"] == "START"), None)
    if start is None:
        sys.exit(f"{args.base_log} has no START row: is it a DC1 BASE log?")
    info = dict(kv.split("=") for kv in start["note"].split())
    rounds = int(info["rounds"])
    script = set(range(1, rounds + 1))

    def rows(log, events, msg):
        return [r for r in log if r["event"] in events and r["msg"] == msg and r["seq"]]

    def seqs(log, events, msg):
        return {int(r["seq"]) for r in rows(log, events, msg)} & script

    test_tx = collections.Counter(int(r["seq"]) for r in rows(base, {"TX"}, "TEST"))
    res_tx = collections.Counter(int(r["seq"]) for r in rows(rover, {"TX"}, "RESULT"))
    test_del = seqs(rover, {"RX", "RX_DUP"}, "TEST")
    res_del = seqs(base, {"RX", "RX_DUP"}, "RESULT")
    test_conf = seqs(base, {"RX", "RX_DUP"}, "OK-TEST")
    res_conf = seqs(rover, {"RX", "RX_DUP"}, "OK-RESULT")
    test_first = {int(r["seq"]) for r in rows(rover, {"RX"}, "TEST") if r["attempt"] == "1"} & script
    res_first = {int(r["seq"]) for r in rows(base, {"RX"}, "RESULT") if r["attempt"] == "1"} & script

    def rssi(log):
        return [float(r["rssi"]) for r in log if r["event"] in ("RX", "RX_DUP") and r["rssi"]]

    def stats(v):
        return f"avg {statistics.mean(v):.0f} dBm, min {min(v):.0f}, max {max(v):.0f}" if v else "n/a"

    delivered = len(test_del) + len(res_del)
    pct = 100.0 * delivered / (2 * rounds)
    verdict = "PASS" if pct >= DC1_PASS_PCT else "FAIL"
    pkts = sum(test_tx.values()) + sum(res_tx.values())
    lines = [
        "D.I.R.T.T. Data & Control requirement 1: LoRa delivery test",
        f"Base log:  {os.path.basename(args.base_log)}   started {start['time']}",
        f"Rover log: {os.path.basename(args.rover_log)}",
        f"Distance:  {args.distance or '(not given; add --distance \"500 m\")'}   "
        f"spreading factor {info.get('sf', '?')}   max tries per message {info.get('max_tries', '?')}",
        "",
        f"{'Message':<26}{'Scripted':>9}{'Delivered':>11}{'1st try':>9}{'Confirmed':>11}",
        f"{'TEST  (base -> rover)':<26}{rounds:>9}{len(test_del):>11}{len(test_first):>9}{len(test_conf):>11}",
        f"{'RESULT (rover -> base)':<26}{rounds:>9}{len(res_del):>11}{len(res_first):>9}{len(res_conf):>11}",
        f"{'Total':<26}{2 * rounds:>9}{delivered:>11}{len(test_first) + len(res_first):>9}"
        f"{len(test_conf) + len(res_conf):>11}",
        "",
        "Delivered = reached the other Pi (counted from the RECEIVER's log), after retries.",
        "Confirmed = the sender got the OK back.",
        f"Radio packets sent for the {2 * rounds} messages (incl. retries): {pkts}",
        f"Signal at rover (from base): {stats(rssi(rover))}",
        f"Signal at base (from rover): {stats(rssi(base))}",
        "",
        f"DELIVERY RATE: {delivered}/{2 * rounds} = {pct:.1f} %   (requirement >= {DC1_PASS_PCT:g} %)   {verdict}",
    ]
    missing = sorted(script - test_del)
    if missing:
        lines.append(f"TESTs never received: {missing}")
    missing = sorted(script - res_del)
    if missing:
        lines.append(f"RESULTs never received: {missing}")
    text = "\n".join(lines)
    print(text)
    out = os.path.splitext(args.base_log)[0] + "_report"
    with open(out + ".txt", "w") as f:
        f.write(text + "\n")
    with open(out + ".csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["seq", "test_tries", "test_delivered", "test_confirmed",
                    "result_tries", "result_delivered", "result_confirmed"])
        for s in sorted(script):
            w.writerow([s, test_tx.get(s, 0), int(s in test_del), int(s in test_conf),
                        res_tx.get(s, 0), int(s in res_del), int(s in res_conf)])
    print(f"\nSaved {out}.txt and {out}.csv (one row per round, for the data report)")


def run_report2(args):
    rover = read_log(args.rover_log)
    losses = [r for r in rover if r["event"] == "LINK_LOST"]
    if not losses:
        sys.exit("No LINK_LOST in the rover log yet.")
    print("D.I.R.T.T. Data & Control requirement 2: dead-link detection")
    print(f"Rover log: {args.rover_log}")
    print(f"Heartbeat every {DC2_HB_PERIOD:g} s, LINK LOST after {DC2_MISS_LIMIT} missed, "
          f"requirement <= {DC2_LIMIT_S:g} s\n")
    offset, offs_note = None, ""
    base = read_log(args.base_log) if args.base_log else []
    if base:            # clock offset between the Pis, from heartbeats seen in both logs
        sent = {r["seq"]: float(r["epoch"]) for r in base if r["event"] == "TX" and r["msg"] == "HEARTBEAT"}
        offs = [float(r["epoch"]) - sent[r["seq"]] for r in rover
                if r["event"] == "RX" and r["msg"] == "HEARTBEAT" and r["seq"] in sent]
        if offs:
            offset = statistics.median(offs)
            offs_note = f"(rover clock - base clock = {offset:+.2f} s, from {len(offs)} heartbeats)"
    offs_off = [float(r["epoch"]) for r in base if r["event"] == "RADIO_OFF"]
    print(f"{'#':<3}{'Last heartbeat':<16}{'LINK LOST at':<14}{'Since last HB':>14}{'Since radio off':>17}  Result")
    worst = 0.0
    for n, r in enumerate(losses, 1):
        m = re.search(r"elapsed=([\d.]+)", r["note"])
        el = float(m.group(1)) if m else float("nan")
        lost_t = float(r["epoch"])
        since_off = ""
        if offset is not None:
            before = [t for t in offs_off if t <= lost_t - offset]
            if before:
                d = lost_t - offset - max(before)
                since_off = f"{d:.1f} s"
                worst = max(worst, d)
        worst = max(worst, el)
        print(f"{n:<3}{datetime.fromtimestamp(lost_t - el):%H:%M:%S}{'':<8}"
              f"{datetime.fromtimestamp(lost_t):%H:%M:%S}{'':<6}{el:>12.1f} s{since_off:>17}  "
              f"{'PASS' if el <= DC2_LIMIT_S else 'FAIL'}")
    print()
    if offs_note:
        print(f"'Since radio off' uses the base's RADIO_OFF time {offs_note}.")
    print("'Since last HB' is an upper bound: the radio went off after the last heartbeat arrived.")
    print(f"Worst case: {worst:.1f} s   (requirement <= {DC2_LIMIT_S:g} s)   {'PASS' if worst <= DC2_LIMIT_S else 'FAIL'}")


def run_check3(args):
    run_dir = args.run_dir
    if not run_dir:
        runs = sorted(glob.glob(os.path.join(LOG_DIR, "demo3_*/")))
        if not runs:
            sys.exit(f"No demo3_* folder in {LOG_DIR}. Give the folder: check3 RUN_FOLDER")
        run_dir = runs[-1]
    print("\n".join(dc3_check(run_dir)[0]))


def run_soil_report(args):
    rows = read_results(args.csv)
    if not rows:
        sys.exit("No rows in that file.")
    print("D.I.R.T.T. Soil sensing: probe cycle and readings vs the reference meter")
    print(f"File: {args.csv}")
    print(f"Pass: cycle <= {CYCLE_LIMIT_S / 60:g} min with all 4 values; moisture, EC and temperature "
          f"within {REF_TOL_PCT:g} % of the meter; pH within {PH_TOL:g}.\n")
    keys = [("moisture_pct", "ref_moisture_pct", "Moist"), ("temp_c", "ref_temp_c", "Temp"),
            ("ec_uScm", "ref_ec_uScm", "EC"), ("ph", "ref_ph", "pH")]
    all_ok, checked, unchecked = True, 0, 0
    for r in rows:
        parts, ok, n_ref = [], r.get("within_10_min") == "yes" and r.get("outcome") == "ok", 0
        for k, ref, label in keys:
            try:
                v, m = float(r[k]), float(r[ref])
            except (ValueError, KeyError, TypeError):
                parts.append(f"{label} ?")
                ok = False
                continue
            n_ref += 1
            if k == "ph":
                good = abs(v - m) <= PH_TOL
                parts.append(f"{label} {v:.2f} vs {m:.2f} ({v - m:+.2f}) {'ok' if good else 'OUT'}")
            else:
                pct = 100.0 * (v - m) / m if m else float("inf")
                good = abs(pct) <= REF_TOL_PCT
                parts.append(f"{label} {v:g} vs {m:g} ({pct:+.0f}%) {'ok' if good else 'OUT'}")
            ok = ok and good
        if n_ref == 0:
            unchecked += 1
            verdict = "no meter readings yet"
        else:
            checked += 1
            all_ok = all_ok and ok
            verdict = "PASS" if ok else "FAIL"
        print(f"trial {r['trial']:>2}: {r.get('total_s', '?')} s, {r.get('outcome', '?')}   " + "   ".join(parts)
              + f"   -> {verdict}")
    if unchecked:
        print(f"\n{unchecked} trial(s) without meter readings: fill in their ref_ columns and run this again.")
    print(f"\nOverall ({checked} trial(s) checked): {'PASS' if all_ok and checked else 'FAIL / incomplete'}")


# =================================================================================================
# MAIN
# =================================================================================================
def main():
    global LOG_DIR, DC1_MESSAGES, DC2_HB_PERIOD, DC2_GRACE_S, DC3_POINTS, DC3_INTERVAL_S, SPREADING_FACTOR
    ap = argparse.ArgumentParser(description="D.I.R.T.T. demo menu")
    sub = ap.add_subparsers(dest="role", required=True)
    for role in ("base", "rover"):
        p = sub.add_parser(role, help=f"run on the {role} Pi")
        p.add_argument("--sim", action="store_true", help="rehearse on one computer: UDP radio, fake hardware")
        p.add_argument("--sim-loss", type=float, default=0.0, help="--sim: fraction of packets to drop")
        p.add_argument("--fast", action="store_true", help="short timings, for testing")
        p.add_argument("--sf", type=int, default=SPREADING_FACTOR, metavar="7-10",
                       help="LoRa spreading factor, the SAME on both Pis")
        p.add_argument("--log-dir", default=LOG_DIR, help="where the logs go (default ~/demo_logs)")
        p.add_argument("--show-oled", action="store_true", help="also print what the OLED shows")
    p = sub.add_parser("report1", help="DC1 delivery rate from both logs")
    p.add_argument("base_log")
    p.add_argument("rover_log")
    p.add_argument("--distance", default="", help='for the report header, e.g. "500 m"')
    p = sub.add_parser("report2", help="DC2 detection times from the logs")
    p.add_argument("rover_log")
    p.add_argument("base_log", nargs="?", default="")
    p = sub.add_parser("check3", help="DC3 received vs logged vs plotted")
    p.add_argument("run_dir", nargs="?", default="")
    p = sub.add_parser("soil-report", help="probe-cycle CSV vs the meter's readings")
    p.add_argument("csv")
    args = ap.parse_args()

    if args.role == "report1":
        return run_report1(args)
    if args.role == "report2":
        return run_report2(args)
    if args.role == "check3":
        return run_check3(args)
    if args.role == "soil-report":
        return run_soil_report(args)

    LOG_DIR = args.log_dir
    if not 7 <= args.sf <= 10:
        sys.exit("--sf must be between 7 and 10")
    SPREADING_FACTOR = args.sf
    if args.fast:
        DC1_MESSAGES, DC2_HB_PERIOD, DC2_GRACE_S, DC3_POINTS, DC3_INTERVAL_S = 20, 1.0, 0.3, 6, 0.5
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    try:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)      # keep running if SSH drops
    except (AttributeError, ValueError):
        pass
    try:
        app = App(args.role, args)
    except ImportError as e:
        sys.exit(f"Could not start: {e}\nThis python ({sys.executable}) is missing a package. Use the "
                 "venv that has them (source ~/soil/venv/bin/activate), or install them into it: "
                 "pip install adafruit-blinka adafruit-circuitpython-rfm9x adafruit-circuitpython-ssd1306")
    except Exception as e:
        sys.exit(f"Could not start: {e}\nCheck SPI is on, the Bonnet is seated, and nothing else "
                 "(rover.py, base.py, an old service) is using the radio.")
    try:
        app.run()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        app.keys.pause()
        if not app.is_base:
            app.shutdown_hardware()
        app.show("DIRTT STOPPED")
        say("stopped")


if __name__ == "__main__":
    main()
