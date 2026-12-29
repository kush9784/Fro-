# FoodNova Pi Station — Raspberry Pi 5

When the **IR sensor** detects a student, the **LCD** shows:

```
Student detected        (16x2 LCD)      Student- Kush Kumawat      (20x4 LCD)
Kush Kumawat  ID- 0248                  detected  ID- 0248
        ↓  then                         Please enter the
Please enter the                        plate.  Photo in 5s
plate...  5s
```

After the 5-second countdown the **camera** takes a photo. The photo goes straight into the FoodNova web app, detection runs automatically, and the LCD shows the result:

```
Food left 23.7%
4 items found
```

Files in this folder:

| File | What it is |
|---|---|
| `station.py` | Runs on the Pi: reads the IR sensor, drives the LCD and camera, and serves the web app at `http://localhost:8765` |
| `index.html` | The FoodNova web app, with the new **Raspberry Pi station** box. Use it on the Pi **and** on GitHub Pages (replace your old `index.html`) |
| `foodnova-station.service` | Starts the station automatically at boot |
| `MATH.md` | Every mathematical model used, with formulas and how it was checked |
| `students.json` | The student list, used one per detection in turn |

---

## 1. Parts

- Raspberry Pi 5 with Raspberry Pi OS (Bookworm, 64-bit)
- 16x2 (or 20x4) character LCD **with an I2C backpack** (4 pins: GND, VCC, SDA, SCL)
- IR obstacle sensor module, for example FC-51 (3 pins: VCC, GND, OUT)
- Raspberry Pi Camera Module 3 (or 2). **The Pi 5 needs the Pi 5 camera cable** (22-pin, narrow end) — the old Pi 4 ribbon doesn't fit. A USB webcam works too.
- Female-to-female jumper wires

## 2. Wiring

Pin numbers are the **physical** pin numbers on the 40-pin header. Pin 1 is at the end of the header farthest from the USB ports, in the inner row. Pin 2 (5V) sits next to it on the board edge.

**LCD (I2C backpack)**

| LCD pin | Pi 5 pin |
|---|---|
| GND | Pin 6 (GND) |
| VCC | Pin 2 (5V) |
| SDA | Pin 3 (GPIO2 / SDA) |
| SCL | Pin 5 (GPIO3 / SCL) |

**IR sensor** — check which type you have, because the power pin is different:

| IR pin | FC-51 / TCRT5000 obstacle sensor (small board, 2 LEDs, blue screw) | HC-SR501 PIR motion sensor (white dome) |
|---|---|---|
| VCC | Pin 1 (**3.3V**) | Pin 4 (**5V**). It doesn't work on 3.3V; its output is still 3.3V, so it's safe |
| GND | Pin 9 (GND) | Pin 9 (GND) |
| OUT | Pin 11 (GPIO17) | Pin 11 (GPIO17) |

The station detects automatically which way your sensor signals (LOW or HIGH), so both types work without settings. A PIR needs about 60 s to settle after power-on, and only reacts to *movement*. A 3-pin **IR receiver** for TV remotes (a black bulb, e.g. TSOP1838) can't detect people and won't work.

**Ultrasonic sensor HC-SR04 (recommended instead of IR)** — start the station with `--sensor ultrasonic`:

| HC-SR04 pin | Pi 5 pin |
|---|---|
| VCC | Pin 1 (3.3V) without resistors, or pin 4 (5V) with the divider |
| Trig | Pin 29 (GPIO5) |
| Echo | Pin 31 (GPIO6), **through a voltage divider** if VCC is 5V, see below |
| GND | Pin 20 (GND) |

> On this Pi a display driver uses GPIO23/24 (pins 16/18), so the sensor goes on pins 29/31. Check any pin with `gpioinfo | grep '"GPIO5"'`: no `consumer=` means it's free.

> ⚠️ The HC-SR04's **Echo pin outputs 5V, which can damage the Pi**. Connect it like this:
> Echo → **1 kΩ** resistor → pin 31, and pin 31 → **2 kΩ** resistor → GND. Two 1 kΩ in series make 2 kΩ.
> That gives 5V × 2/3 ≈ 3.3V.
> A **HC-SR04P** or **RCWL-1601** (the 3.3V versions) can instead go on pin 1 (3.3V) with Echo wired straight to pin 31, no resistors. (A normal HC-SR04 on 3.3V works on some boards too, as it does here.)

Point the sensor where the student stands or where the tray arrives. At start-up it measures the empty distance (for example 90 cm to the wall) and then triggers when something comes closer than 60% of that, at most 35 cm. Set a fixed distance with `--us-threshold 25`.

Test it on its own first:

```bash
venv/bin/python station.py --test-ultrasonic
```

It prints the distance live. Move your hand closer and it should say DETECTED. If it says FAIL, check the wiring, especially that Trig and Echo aren't swapped.

To make it permanent in the autostart service, edit `~/.config/systemd/user/foodnova-station.service` so the start line ends with `station.py --sensor ultrasonic`. Then run `systemctl --user daemon-reload && systemctl --user restart foodnova-station`.

**Servo SG90 / MG90S** — opens to 90° when a student is detected, closes to 0° after the photo:

| Servo wire | Pi 5 pin |
|---|---|
| Orange / yellow (signal) | Pin 32 (GPIO12) |
| Red (+5V) | Pin 4 (5V) |
| Brown / black (GND) | Pin 34 (GND) |

Start the station with `--servo-pin 12`. Test it on its own first: `venv/bin/python station.py --test-servo --servo-pin 12`. It opens and closes 3 times, then sweeps 0–180° so you can choose your angles. Change them with `--servo-open 90 --servo-closed 0`.

> If the Pi restarts or the screen flickers when the servo moves, the power supply is too weak. Use the official 27W Pi 5 supply, or power the servo from a separate 5V supply and connect its GND to a Pi GND pin.

**DC motor with L298N driver** — runs **forward for 5 s after each detection**, then stops, and the station is ready for the next student. Start the station with `--motor`.

| L298N | Connect to |
|---|---|
| ENA (pull off its jumper) | Pi pin 33 (GPIO13) |
| IN1 | Pi pin 36 (GPIO16) |
| IN2 | Pi pin 37 (GPIO26) |
| GND screw terminal | Battery black **and** Pi pin 39 (GND) |
| 12V screw terminal | Battery red |
| OUT1 / OUT2 | The two motor wires |
| 5V screw terminal | Nothing |

Test it on its own first: `venv/bin/python station.py --test-motor`. It runs forward 2 s, backward 2 s, then one real 5-second run. Ctrl+C stops it at once. If it turns the wrong way, swap the two motor wires or add `--motor-reverse`.

**Buzzer (optional):** active buzzer + to pin 12 (GPIO18), − to pin 14 (GND). Start with `--buzzer-pin 18`. It beeps on detect, photo, result and error.

**Camera:** Pi 5 power **off**, lift the latch on the **CAM/DISP 0** connector, insert the narrow end of the cable with its metal contacts facing the connector's contacts, and press the latch down. If unsure, check the cable diagram in the Raspberry Pi camera documentation.

> Power the Pi off before connecting or moving wires.
> Most I2C LCD backpacks work fine on 5V with the Pi. If yours behaves strangely, an I2C level shifter is the fully safe option.

## 3. Turn on I2C and check the hardware

```bash
sudo raspi-config        # Interface Options -> I2C -> Enable, then reboot
sudo apt update
sudo apt install -y i2c-tools python3-picamera2 python3-gpiozero python3-lgpio
i2cdetect -y 1           # the LCD shows up as 27 (most) or 3f
rpicam-hello -t 3000     # camera preview for 3 s (use libcamera-hello on older images)
```

- **No `27` or `3f` in the i2cdetect grid?** Check SDA/SCL aren't swapped and that I2C is enabled.
- **LCD lights up but shows only blocks or nothing?** Turn the small blue contrast screw on the back of the backpack.
- **IR sensor:** its small LED should light when your hand is in front of it. Turn its blue screw to set the distance (about 10–20 cm works well).

## 4. Install the station

Copy this folder to the Pi as `~/foodnova` (USB stick, `scp`, or `git clone` your repo), then:

```bash
cd ~/foodnova
python3 -m venv --system-site-packages venv     # system packages = picamera2 + gpiozero
venv/bin/pip install RPLCD smbus2
venv/bin/python station.py
```

First run the self-test, which checks the LCD, the IR sensor and the camera one by one:

```bash
venv/bin/python station.py --selftest
```

Then start the station. You should see `FoodNova Ready / Waiting student` on the LCD, and in the terminal:

```
Web app:  http://localhost:8765/   (other devices: http://192.168.x.x:8765/)
```

## 5. Open the web app and connect

**Option A — on the Pi itself (recommended):** open Chromium on the Pi at `http://localhost:8765/`. The page connects to the station automatically.

**Option B — your GitHub Pages site:** open `https://kush9784.github.io/<repo>/?station=http://127.0.0.1:8765` in Chromium on the Pi. You can also type the address into the **Raspberry Pi station** box and press **Connect**. Chrome may ask to let the site access devices on your local network — click **Allow**.

Then, once:

1. Enter your Gemini API key and tick **Remember key on this device**, so the kiosk never asks again.
2. Keep **Run detection automatically when the Pi sends a photo** ticked.
3. Press **Test trigger** to run a full cycle without the IR sensor.

The station box shows each step live: READY → STUDENT → PLATE 5s → PHOTO → DETECTING → DONE. It also shows the **IR sensor live**: "clear", or "DETECTED" when your hand is in front of it.

- **Changing the student:** type a name and ID in the station box and press **Set on Pi**. The LCD shows that student from the next cycle.
- **Results:** student name and ID go into the CSV and JSON exports. The LCD shows coverage with its ± uncertainty. Every result is also saved on the Pi in `captures/results.csv`, which you can download from `http://localhost:8765/api/results.csv`.

## 6. Start everything automatically at boot

**Station service:**

```bash
mkdir -p ~/.config/systemd/user
cp ~/foodnova/foodnova-station.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now foodnova-station
sudo loginctl enable-linger $USER          # start even before the desktop logs in
journalctl --user -u foodnova-station -f   # live log (Ctrl+C to exit)
```

**Chromium in full-screen kiosk mode** (Pi 5 desktop uses labwc):

```bash
mkdir -p ~/.config/labwc
echo 'chromium-browser --kiosk --noerrdialogs --disable-session-crashed-bubble http://localhost:8765/ &' >> ~/.config/labwc/autostart
```

If your image uses the older desktop (wayfire), put the same command in `~/.config/wayfire.ini` under `[autostart]` as `foodnova = chromium-browser --kiosk http://localhost:8765/`. Some newer images name the browser `chromium` instead of `chromium-browser`.

## 6b. Student list (one student per detection)

`students.json` holds the students in order. Each detection uses the next one, and after the last it starts again from the first:

```json
[
  {"name": "Kush Kumawat", "id": "0248"},
  {"name": "Siddharth Gahlawat", "id": "0314"},
  {"name": "Adviti Sharma", "id": "0182"},
  {"name": "Pari Sharma", "id": "0138"},
  {"name": "Yug Yadav", "id": "0174"},
  {"name": "Divisha Jain", "id": "0065"}
]
```

- **Adding or removing students:** edit the file (`nano ~/foodnova/students.json`), keeping the commas and quotes exactly like this, then restart the station.
- **Remembered position:** the station saves its place in `captures/roster_state.json`, so after a restart it continues with the next student.
- **On the LCD:** while waiting it shows `Next: <name>`. On detection it shows `Student detected / <name> ID- <id>`.
- **In the web app:** the station box shows `Next student: #2/6 …`. Use **◀ ▶** to skip, and **↺ From 1** to start the list again. Typing a name and pressing **Use once** uses that name for the next detection only; the list then continues where it was.

## 7. IR sensor not working — step by step

Stop the station first (Ctrl+C, or `systemctl --user stop foodnova-station`), then run the live IR test:

```bash
cd ~/foodnova
venv/bin/python station.py --test-ir
```

Keep the sensor clear for 2 s, then wave your hand in front of it. You'll see lines like:

```
 raw  filtered(EWMA)            state
  HI   0.00 |                    |  clear
  lo   0.73 |##############      |  BLOCKED <-- detected
```

| What you see | Meaning and fix |
|---|---|
| `FAIL: the Pi could not read the IR pin` | GPIO libraries are missing, or another program is using the pin. Run `sudo apt install -y python3-lgpio python3-gpiozero` and stop any other station.py. |
| `raw` never changes when you wave | Signal isn't reaching pin 11: check OUT → pin 11 and GND → pin 9. FC-51: does its second LED light up? If not, turn the blue screw. PIR: VCC must be on 5V (pin 4), and wait 60 s. |
| `raw` changes but state stays `clear` | The movement was too short. Try `--ir-alpha 0.6`. |
| `WARNING: pin keeps flipping while idle` | Loose wire, or the sensitivity screw is too high. Reseat the jumpers and turn the screw back. |
| It works in `--test-ir` but not in the station | Another copy is running (`systemctl --user status foodnova-station`). The station also waits until the sensor has been clear for 1 s before the next student. |

Until it works, the **Test trigger** button runs the full cycle without the sensor.

## 8. Settings you can change

Add these after `station.py`, either on the command line or in the service's `ExecStart` line:

| Option | Default | Use it when |
|---|---|---|
| `--students other.json` | students.json | use a different student list |
| `--countdown 5` | 5 | changing the "Please enter the plate" wait |
| `--student-seconds 3.5` | 3.5 | changing how long the student screen shows |
| `--lcd-cols 20 --lcd-rows 4` | 16x2 | you have a 20x4 LCD |
| `--lcd-address 0x3F` | 0x27 | i2cdetect showed `3f` |
| `--ir-pin 27` | 17 | IR OUT is on another GPIO (BCM number) |
| `--ir-polarity low` / `high` | auto | force the sensor direction instead of auto-detecting |
| `--ir-alpha 0.6` | 0.35 | faster reaction to short movements (see MATH.md §1) |
| `--ir-pull none` | up | sensor output is push-pull (some PIRs) |
| `--ir-backend lgpio` | auto | force a GPIO library (gpiozero → lgpio → pinctrl are tried in turn) |
| `--buzzer-pin 18` | off | buzzer connected |
| `--servo-pin 12` | off | servo connected (opens on detect, closes after the photo) |
| `--motor` | off | tray motor connected (runs after each detection) |
| `--motor-seconds 5` | 5 | how long the motor runs |
| `--motor-speed 70` | 100 | motor speed in % |
| `--motor-reverse` | off | run the motor the other way |
| `--motor-when success` | always | run only when detection worked (default: after every photo) |
| `--servo-open 90 --servo-closed 0` | 90 / 0 | servo angles |
| `--servo-speed 120` | 180 | slower or faster servo movement (°/s) |
| `--sensor ultrasonic` | ir | an HC-SR04 ultrasonic sensor is connected instead of IR |
| `--us-threshold 25` | auto | trigger when something is closer than 25 cm |
| `--us-trig 5 --us-echo 6` | 5 / 6 | ultrasonic on other GPIO pins (BCM numbers) |
| `--temp-c 35` | 30 | room temperature, for the speed of sound |
| `--camera usb` | auto | forcing a USB webcam |
| `--hflip --vflip` | off | the photo is upside down |
| `--sim --sim-image plate.jpg` | — | testing on any computer without the hardware (press Enter to trigger) |

Photos are saved in `~/foodnova/captures/`. The last 300 are kept.

## 9. Mathematical models in the web app

Open **∑ Mathematical model settings** in the left panel:

- **Plate inner diameter (cm)** — turns coverage into cm² and grams
- **Boundary error σ_b** — sets how wide the ± uncertainty is
- **Leftover shape exponent γ** — 1.0 for a flat layer, 1.5 for heaped food
- **Density / thickness table** — used by the volumetric mass model

Each scan's **Mathematical models** panel shows the formulas with that scan's numbers: coverage ± 95% CI (with a Monte Carlo check), plate tilt, cm², grams, before/after waste and image quality.

- **Before/after waste:** press **Set before** on the pre-meal scan in Session history. Later scans are compared with it.
- **Learning grams:** enter "Post-meal edible leftover (g)" after a scan. The app fits m = k·A from your weighed scans.

The full explanation is in `MATH.md`.

## 10. Troubleshooting

| LCD / page shows | Fix |
|---|---|
| `Web app offline / Photo saved` | Open the web app (step 5). The photo is still saved in `captures/`. |
| `Set API key in web app` | Enter the Gemini key in the page and tick **Remember key**. |
| `Detection failed …` | The error scrolls on the LCD and shows in full in the page. Usually an API key restriction or quota issue. |
| Station badge says OFFLINE | `station.py` isn't running, or the address in the station box is wrong. |
| Triggers again and again | Turn the IR sensor's screw to shorten its range, or try `--ir-active-high`. |
| `Camera … not found` | Reseat the ribbon (power off), check with `rpicam-hello`, or use `--camera usb`. |

If you restrict your Gemini API key to websites, also add `http://localhost:8765/*` so the kiosk page can use it.
