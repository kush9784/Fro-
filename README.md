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

**IR sensor**

| IR pin | Pi 5 pin |
|---|---|
| VCC | Pin 1 (**3.3V** — keeps the OUT signal safe for the Pi) |
| GND | Pin 9 (GND) |
| OUT | Pin 11 (GPIO17) |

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

You should see `FoodNova Ready / Waiting student` on the LCD, and in the terminal:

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

The station box shows each step live: READY → STUDENT → PLATE 5s → PHOTO → DETECTING → DONE. Student name and ID go into the **Student name / Student ID** fields and into the CSV and JSON exports.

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

## 7. Settings you can change

Add these after `station.py`, either on the command line or in the service's `ExecStart` line:

| Option | Default | Use it when |
|---|---|---|
| `--student-name "Kush Kumawat"` `--student-id 0248` | as shown | changing the student |
| `--countdown 5` | 5 | changing the "Please enter the plate" wait |
| `--student-seconds 3.5` | 3.5 | changing how long the student screen shows |
| `--lcd-cols 20 --lcd-rows 4` | 16x2 | you have a 20x4 LCD |
| `--lcd-address 0x3F` | 0x27 | i2cdetect showed `3f` |
| `--ir-pin 27` | 17 | IR OUT is on another GPIO (BCM number) |
| `--ir-active-high` | off | the sensor triggers the wrong way round (fires when nothing is there) |
| `--camera usb` | auto | forcing a USB webcam |
| `--hflip --vflip` | off | the photo is upside down |
| `--sim --sim-image plate.jpg` | — | testing on any computer without the hardware (press Enter to trigger) |

Photos are saved in `~/foodnova/captures/`. The last 300 are kept.

## 8. Troubleshooting

| LCD / page shows | Fix |
|---|---|
| `Web app offline / Photo saved` | Open the web app (step 5). The photo is still saved in `captures/`. |
| `Set API key in web app` | Enter the Gemini key in the page and tick **Remember key**. |
| `Detection failed …` | The error scrolls on the LCD and shows in full in the page. Usually an API key restriction or quota issue. |
| Station badge says OFFLINE | `station.py` isn't running, or the address in the station box is wrong. |
| Triggers again and again | Turn the IR sensor's screw to shorten its range, or try `--ir-active-high`. |
| `Camera … not found` | Reseat the ribbon (power off), check with `rpicam-hello`, or use `--camera usb`. |

If you restrict your Gemini API key to websites, also add `http://localhost:8765/*` so the kiosk page can use it.
