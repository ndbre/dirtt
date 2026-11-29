# December demo: LoRa remote control, soil probe, heat map

## Demo day: `dirtt.py`, every demo picked with the Bonnet buttons

`dirtt.py` runs all the graded demos from one menu on the OLED. The same file goes on both Pis.
- **Rover:** `python3 dirtt.py rover`
- **Base:** `python3 dirtt.py base`

Pick a demo on the base and the rover follows over LoRa. Picking on the rover works too. It uses
`link.py`, `rover.py`, `base.py` and `heatmap.py`, so copy the whole folder to both Pis.

| Buttons | Menu | In a demo |
|---|---|---|
| A | up | demo extra (on screen) |
| B | down | demo extra (on screen) |
| C | choose | the demo's main action (on screen) |
| **hold C** (1 s) | | **stop, back to the menu** |

The keyboard does the same: `a` `b` `c`, `q` = hold C, and `1`-`9`/`0` jump to a menu item.

| # | Menu item | What happens | Pass mark |
|---|---|---|---|
| 1 | DC1 delivery | Carry the rover out, press C on the base. 50 TEST→OK and 50 RESULT→OK rounds, up to 5 tries each. The rover sends back what it received, so the base screen shows the delivery rate and PASS/FAIL at the end. | ≥ 90 % |
| 2 | DC2 dead link | Heartbeat every 5 s. C on the base = radio off (and back on). The rover's screen shows LINK LOST and the time; when the radio is back on, the base shows it too. | ≤ 20 s |
| 3 | DC3 results CSV | C on the base: the rover sends 20 results with time + simulated GPS. The base saves each one to `results.csv` before answering OK, then redraws the heat map, then checks row by row. | ≥ 90 % logged |
| 4 | Soil probe cycle | C = one timed cycle: down (tilt-guarded), settle, read, average, up. A = raise the probe. The CSV has empty `ref_` columns: type in the meter's readings, then run `dirtt.py soil-report FILE`. | ≤ 10 min, 4 values; ±15 % (pH ±0.5) |
| 5 | Soil rock stop | Put something solid under the probe, then C. It must stop (tilt guard) and raise fully. The screen counts passes. | 5 of 5, ≤ 10 mm |
| 6 | Drive timed run | Tape out `COURSE_M` (5 m). A/B = speed. C = GO; A as it crosses the start line; C at the finish (stops). Use it for the ramp too. | ≥ 0.5 m/s |
| 7 | Remote control | The usual keyboard driving and probing (`base.py` / `rover.py`), in the tmux window. | |
| 8 | Info / IP | Each Pi's hostname, IP address, power status (under-voltage!) and uptime. A/B flip pages. | |
| 9, 10 | Shut down rover / base | C confirms. Unplug about 20 s later. | |

**Logs** go to `~/demo_logs/` on each Pi. The base also serves them at
`http://<base>.local:8080`, with the latest DC3 heat map. The DC1/DC2/DC3 logs have the same
format as your teammate's scripts, and so do the reports:
- `python3 dirtt.py report1 BASE_LOG ROVER_LOG --distance "500 m"`: full DC1 table (copy the rover's log over first)
- `python3 dirtt.py report2 ROVER_LOG BASE_LOG`
- `python3 dirtt.py check3 [RUN_FOLDER]`

**Before demo day: check these settings at the top of `dirtt.py`:**
- `GPS_ORIGIN`: the field's corner, for the simulated DC3 positions.
- `ACT_SPEED_MM_S`: 203 mm ÷ the seconds one full stroke takes. Used for the rock-stop travel
  estimate. The graders may still want a ruler measurement; the CSV has a column for it.
- `COURSE_M`: the length of your taped speed course.
- `SPREADING_FACTOR`: must be the same on both Pis.

The rover settings (`EXTEND_S`, `TILT_LIMIT_DEG`, ...) stay in `rover.py`.

**Start at boot.** No laptop is needed in the field. On each Pi:
```
source ~/soil/venv/bin/activate
./install_service.sh rover        # or base
```
- It runs `dirtt.py` in tmux at every boot. Watch it or use the keyboard with
  `tmux attach -t dirtt` (leave with Ctrl+B, then D).
- It turns off the older `dirtt-rover` service if that one is on: two programs can't share the
  radio.
- To run `rover.py` / `base.py` by hand, stop it first: `sudo systemctl stop dirtt-demo`.

**Rehearse on one computer.** In two terminals, from this folder:
- `HOME=/tmp/b python3 dirtt.py base --sim --fast`
- `HOME=/tmp/r python3 dirtt.py rover --sim --fast`

`--sim-loss 0.2` drops 20 % of packets. In `--sim` the rock-stop demo always "hits a rock".

---

The two programs below (`rover.py`, `base.py`) are what menu item 7 runs. They also still work on
their own. They talk over the LoRa Bonnets:

- **`rover.py`** on the rover Pi (Pi 3 B). Answers heartbeats, drives the MDDRC10 from
  GPIO18/19, runs the actuator on a DRV8871 from GPIO17/27 and the automatic soil probe, and sends each result to the base until it's
  acknowledged.
- **`base.py`** on the base Pi (Pi 5). Keyboard control, link status, saves the results, and
  redraws the heat map with every new reading. It also serves a web page with the map and a
  table of readings.

`link.py` (the message format) goes on **both** Pis. `heatmap.py` (the team's plotting code) goes
on the base. This builds on the team's `rover.py`: the radio setup, the soil-sensor reading, the
results-file upload and the heat maps all come from it.

## What the operator can do

| Key (on the base) | Does |
|---|---|
| hold `w`/`s` or ↑/↓ | drive forward / reverse (DRIVE mode) |
| hold `a`/`d` or ←/→ | pivot left / right |
| hold `q`/`e` | arc forward-left / forward-right |
| let go | stop (the rover also stops by itself 1 s after the last drive packet) |
| `+` / `-` | speed ±10 % (the rover caps driving at 60 %) |
| `m` | switch DRIVE ↔ PROBE mode (only needed for the MDDRC10 fallback, below) |
| `p`, then `x y`, Enter | **probe**: probe down, settle, read the soil for 20 s, average the last 5 readings, probe up, save, send to the base |
| `j` / `u` | probe down / up for 1 s |
| `R` | probe all the way up (runs up for 25 s; the actuator's limit switch stops it) |
| SPACE or `x` | **STOP everything** (motors and actuator) |
| `h` | redraw the heat map |
| Esc | quit (sends STOP first) |

With the DRV8871 you can probe from DRIVE mode: the rover stops the wheels first and ignores
drive keys until the probe is done. The rover refuses driving in PROBE mode, and (MDDRC10
fallback only) probing in DRIVE mode, and says so on the base's screen.

## Hardware for the demo

Full wiring diagram: [`wiring/rover_wiring.png`](wiring/rover_wiring.png) (SVG next to it,
generated by `wiring/make_rover_wiring.py`; edit the script, not the SVG).

- MDDRC10 switch on **MIX**. RC1 ← rover Pi **GPIO18**, RC2 ← **GPIO19**, RC GND ← **GND**.
  Use the holes labelled 18, 19 and GND on the LoRa Bonnet's breakout row. RC +5V not connected.
- **Drive motors** on the MDDRC10 outputs as in `../Drivetrain/motor_test/README.md`.
- **Linear actuator: Adafruit DRV8871** (`ACT_DRIVER = "drv8871"`).
  - **Signals:** IN1 ← **GPIO17**, IN2 ← **GPIO27**, GND ← Pi **GND** (the Bonnet holes labeled 17, 27, GND).
    **Not 23/24:** the Bonnet connects those to the radio's DIO1/DIO2, which drive them, so the Pi
    can't pull them high (Adafruit's radio-bonnet pinout). The Bonnet also uses 4, 22 and 25.
    3.3 V logic is fine. Both inputs are pulled down, so the actuator stays off while the Pi boots.
  - **Power:** VM from the MDDRC10's **VB+** terminal (after the relay, so the E-stop stops the
    actuator too) through a **5 A inline fuse**; GND to the − bus. OUT1/OUT2 to the actuator.
  - The board's 30k RLIM limits the current to about 2 A. That is not a force limit for the probe:
    the rover lifts long before the current rises. The tilt guard is what stops it on a rock.
  - **Fallback without the DRV8871:** set `ACT_DRIVER = "mddrc10"`, plug the actuator into one
    MDDRC10 output in place of the motors (12 V off while swapping) and use PROBE mode (`m`).
- Soil sensor: the USB–RS485 adapter, same as before.
- **Tilt sensor: MPU-6050 (GY-521 board).**
  - **Wiring:** VCC to Pi 3.3 V, GND to GND, SDA and SCL to the SDA/SCL holes on the Bonnet. It
    shares I2C with the OLED: the OLED is at 0x3C and the MPU-6050 at 0x68. `i2cdetect -y 1` should
    show both.
  - **Mounting:** screw it **flat and tight to the chassis**, not the tower. Foam tape or a loose
    mount turns actuator vibration into fake tilt.

## Install

On **both** Pis (inside the venv the team already uses):
```
pip install adafruit-circuitpython-rfm9x adafruit-circuitpython-ssd1306
```
Rover Pi, also (and turn on I2C: `sudo raspi-config` → Interface Options → I2C):
```
pip install minimalmodbus pigpio smbus2
sudo apt install pigpio && sudo systemctl enable --now pigpiod
```
Base Pi, also:
```
pip install numpy matplotlib
```
Copy `link.py` + `rover.py` to the rover's home folder, and `link.py` + `base.py` + `heatmap.py`
to the base's. Or clone the repo and run them from `code/Demo/`. Keep `font5x8.bin` in the home
folder on both, as before.

## Check before the demo (settings at the top of `rover.py`)

| Setting | Why |
|---|---|
| `EXTEND_S`, `RETRACT_S` (15 s / 18 s) | Time one full actuator stroke and set these a little longer. The actuator's limit switches stop it at the ends. |
| `ACT_DRIVER` ("drv8871") | "mddrc10" only if the DRV8871 isn't wired (fallback above). |
| `ACT_EXTEND_SIGN` (+1) | If "probe down" pulls it up, set -1 (or swap the actuator's two wires). Check with `j` before the first full probe. |
| `READ_S` (20 s) | How long it reads in the ground. The team's survey used 60 s; pH drifts at first. |
| `SENSOR_PORT` | Your adapter's `/dev/serial/by-id/...` name (from the team's code). |
| `MAX_DRIVE_PCT` (60) | Speed cap while driving. |
| `TILT_LIMIT_DEG` (0.75°) | Tilt that stops the probe. Run `python3 rover.py --tilt-test` (stop the service first). It prints the live angle: watch it while you lift the front a few mm by hand and while the probe goes into soft ground, then set the limit between the two. |
| `TILT_REQUIRED` (True) | With True, the rover refuses to probe if the MPU-6050 isn't answering. Set False only to test without it. |

## Run

Rover (over SSH, or as a service; see below):
```
python3 rover.py
```
Base (on the base Pi, or over SSH from the laptop):
```
python3 base.py
```
Then open `http://<base hostname>.local:8080` on the laptop or projector for the live map and
table. Campus Wi-Fi often blocks laptop-to-Pi connections. A phone hotspot that all three join is
simplest.

Files:
- **rover:** `~/soil/probe_results.csv`, kept even after it's sent.
- **base:** `~/soil/base_results.csv` (duplicates removed) and `~/soil/base_web/heatmap.png`.

### Rover as a service (starts at boot, restarts if it crashes)

`/etc/systemd/system/dirtt-rover.service`, with your user name and venv path:
```
[Unit]
Description=D.I.R.T.T. rover
After=pigpiod.service network.target
Wants=pigpiod.service

[Service]
User=<user>
WorkingDirectory=/home/<user>
ExecStart=/home/<user>/<venv>/bin/python /home/<user>/rover.py
Restart=on-failure

[Install]
WantedBy=multi-user.target
```
Then run `sudo systemctl enable --now dirtt-rover`, and see its output with
`journalctl -u dirtt-rover -f`. Stop the service before running the team's old `rover.py`: both
use the radio.

## How the link works

- **Heartbeat:** the base sends one every 2 s. The rover answers with its status (mode, what it's
  doing, the last event, results waiting to send), then up to 2 result lines.
- **Results:** sent with ACK, and resent after every heartbeat until the base has them. The base
  ignores repeats, so a lost ACK can't create a duplicate point.
- **Driving:** while a drive key is held, the base sends a drive packet 5 times a second, with no
  ACK, and pauses heartbeats so the rover never transmits over it.
  - The rover stops if no drive packet arrives for 1 s.
  - No packet of any kind for 10 s means the link is lost: the drive motors stop. A probe already
    running finishes and saves its result.
- **Commands** (STOP, mode, probe, actuator) are sent with ACK and retries.
  - The Adafruit library's `send_with_ack()` ignores everything else while it waits. A command
    and a status reply sent at the same moment then cancel each other out for about 4 s.
  - `link.reliable_send()` keeps answering while it waits, so that can't happen.
- **Compatibility:** message types 1–4 and the first five status bytes match the team's original
  `bot.py`.

## Testing without radios

Run both on one computer, in two terminals:
```
python3 rover.py --sim --fast --data-dir /tmp/r
python3 base.py  --sim --data-dir /tmp/b
```
- `--sim` replaces the radios with UDP and behaves like the Adafruit library.
- `--sim-loss 0.2` drops 20 % of packets.
- `--fast` shortens the probe timings.
- A probe at grid x = 9 plays "hit a rock": the simulated tilt sensor tips 2° partway down.
- The simulated soil sensor makes up a field from the grid position.

Tested this way with no loss and with 20 % loss:
- 9 probes on a 3 × 3 grid: all saved, no duplicates.
- Heat map and web page drawn.
- Driving starts, then stops on key release.
- Wrong-mode commands refused.
- STOP mid-probe works.
- A blocked probe is raised again and nothing is saved.
- Link loss stops the motors.

**Not yet run on the real radios, sensor or MDDRC10.**

## Known limits (demo version)

- **The grid position is what the operator types.** There's no GPS yet.
- **After a STOP mid-probe, the probe stays where it stopped.** Press `R` to bring it up.
- **The tilt guard stands in for stall detection.**
  - The actuator is far stronger than the job, so its current barely rises and it never stalls.
    If the probe hits something hard, the rover's front lifts first.
  - Before each probe, the rover takes 1 s of "level" readings. If the tilt goes past
    `TILT_LIMIT_DEG` for 0.2 s while the probe goes down, it stops, raises the probe, saves
    nothing, and the base shows "probe stopped: rover started to tip".
  - **The force limit is therefore about the rover's weight on the probe side.** Ballast raises
    it.
  - A load cell would measure the actual force; that's the next step.
- **No battery reading yet.** The base shows "n/a".
