# Build a Raspberry Pi 4 Wardriver with warscan — Step by Step

A complete build guide for a GPS wardriver on a Raspberry Pi 4 using **warscan**
(https://github.com/CyberDiary2/warscan). warscan is one Python file: it scans
Wi-Fi with `iw` (no Kismet, no monitor mode), reads **any** GPS (gpsd or raw NMEA
serial), logs to SQLite + a WiGLE-ready CSV, and serves a live map dashboard — all
from one command.

> **Use it legally.** Wardriving here means **passively mapping access points that
> already broadcast their presence** — it does not connect to, deauth, or attack
> anything. Map areas you're allowed to, follow your local laws, and don't upload
> other people's networks anywhere they'd object. This is for learning and for
> mapping your own environment.

---

## Video outline (so you can follow a narrative)

1. What we're building + why it's different (no Kismet, works with any GPS)
2. Parts
3. Flash the SD card
4. First boot + SSH
5. Install the software
6. Plug in and check the GPS
7. Add the Wi-Fi scanning adapter
8. Run a scan + open the live map
9. Take it mobile + upload to WiGLE
10. (Optional) make it auto-start
11. Troubleshooting

---

## 1. Parts

| Part | Notes |
|------|-------|
| Raspberry Pi 4 (2GB+ is plenty) | A Pi 3B+ or Pi 5 works too |
| microSD card, 16GB+ | Class 10 / A1 |
| USB-C power supply | The official one avoids under-voltage |
| **GPS receiver** | **Any** NMEA USB GPS (u-blox 7/8, VK-172, GlobalSat BU-353, etc.) |
| **Wi-Fi adapter for scanning** | A second adapter is strongly recommended — e.g. Alfa AWUS036ACH (rtl8812au) |
| (Optional) battery pack | For walking/driving; any 5V/3A USB power bank |
| (Optional) case with antenna room | Keep the GPS where it can see the sky |

**Why a second Wi-Fi adapter?** If you scan on the same adapter that carries the
Pi's own network connection, the channel-hopping briefly knocks the Pi off the
network. Give the Pi its uplink (Ethernet, or the built-in Wi-Fi), and let the
**second** adapter do the scanning. warscan will even refuse to scan the uplink by
default.

---

## 2. Flash the SD card

We use **Raspberry Pi OS Lite (64-bit)** — no desktop needed, it's a headless box.

1. On your computer, install **Raspberry Pi Imager**: https://www.raspberrypi.com/software/
2. Insert the microSD card.
3. Open Imager:
   - **Choose Device:** Raspberry Pi 4
   - **Choose OS:** *Raspberry Pi OS (other)* → **Raspberry Pi OS Lite (64-bit)**
   - **Choose Storage:** your SD card
4. Click the **gear / "Edit Settings"** (OS customisation) — this is the part that
   saves you a monitor and keyboard:
   - **Set hostname:** `warscan`
   - **Enable SSH** → *Use password authentication* (or paste a public key)
   - **Set username and password:** username `ops`, and a password you'll remember
     *(change it later — don't reuse an important password)*
   - **Configure wireless LAN:** your home Wi-Fi SSID + password + your country
     *(this is the Pi's uplink so you can SSH in; skip if you'll use Ethernet)*
   - **Locale:** set your timezone and keyboard
5. **Save**, then **Write**. Wait for it to flash and verify.
6. Eject, pop the SD card into the Pi.

---

## 3. First boot + SSH in

1. Put the SD card in the Pi, connect Ethernet (recommended) or rely on the Wi-Fi
   you configured, and power it on. Give it ~60–90 seconds on first boot.
2. From your computer, SSH in by hostname:
   ```bash
   ssh ops@warscan.local
   ```
   If `.local` doesn't resolve, find the Pi's IP from your router and use that:
   ```bash
   ssh ops@192.168.x.x
   ```
3. Accept the host key, enter your password.

---

## 4. Update the system

```bash
sudo apt update && sudo apt full-upgrade -y
sudo reboot
```
Wait a minute, then SSH back in.

---

## 5. Install the software

```bash
# scanning + GPS + dashboard dependencies
sudo apt install -y git iw gpsd gpsd-clients python3-flask

# get warscan
cd ~
git clone https://github.com/CyberDiary2/warscan.git
```

> **Important — install Flask system-wide (as above).** warscan needs root for
> `iw scan`, so you run it with `sudo` (as root). A per-user `pip install flask`
> lands in your home folder and is invisible to root, so the dashboard would say
> Flask is missing. The `python3-flask` apt package is visible to root — use that.

---

## 6. Plug in and check the GPS

Plug the USB GPS into the Pi. It usually appears as `/dev/ttyACM0` or `/dev/ttyUSB0`.

Check gpsd sees it and gets a fix. **Put the antenna near a window or outside** —
GPS needs a clear view of the sky and will **not** fix indoors:

```bash
cgps -s
```
You want to see **2D or 3D fix** with real latitude/longitude and 4+ satellites
"used". Press `q` to quit. If it says NO FIX with 0 satellites used, move the
antenna outside and wait a minute — that's placement, not software.

> **Any GPS works.** If yours isn't on gpsd, warscan can read it directly:
> `sudo python3 ~/warscan/warscan.py --gps /dev/ttyUSB0` (any NMEA receiver),
> and `--baud 4800` if your GPS uses a different baud rate.

---

## 7. Add the Wi-Fi scanning adapter

Plug in your second adapter (e.g. the Alfa). Check what interfaces exist:

```bash
sudo iw dev
```
You'll see your built-in Wi-Fi (`wlan0`) and the adapter (`wlan1`). Confirm which
one is your uplink (the one carrying your connection):

```bash
ip route show default    # the "dev xxx" is your uplink — don't scan that one
```

> **Alfa AWUS036ACH / rtl8812au gotcha:** if `iw dev` doesn't show the Alfa, it
> needs the `rtl8812au` driver:
> ```bash
> sudo apt install -y dkms git
> git clone https://github.com/aircrack-ng/rtl8812au.git
> cd rtl8812au && sudo make dkms_install && sudo reboot
> ```

---

## 8. Run a scan + open the live map

One command runs the scan, the GPS reader, and the dashboard together:

```bash
sudo python3 ~/warscan/warscan.py
```
- It auto-picks a non-uplink Wi-Fi adapter and auto-detects the GPS.
- To force the scanning adapter: add `-i wlan1`.
- Logs are written to `~/warscan-logs/` (owned by you, even under sudo).

On your computer's browser, open:
```
http://warscan.local:5051        (or http://<the Pi's IP>:5051)
```

You'll see:
- **Stat cards:** networks, with-GPS, open, sightings
- **A live map** with color-coded access points (🔴 Open · 🟠 WEP · 🟡 WPA ·
  🟢 WPA2 · 🔵 WPA3), clustered, click a dot for SSID/BSSID/channel/signal
- **Encryption filter** (click a type to show/hide it)
- **Channel** and **signal-strength** charts
- **Top SSIDs**

Press **Ctrl-C** in the terminal to stop everything.

> The map only plots networks seen **while GPS has a fix**. Get the fix first
> (step 6), then drive/walk.

---

## 9. Take it mobile + upload to WiGLE

- Power the Pi from a USB battery pack. SSH in over the Pi's own Wi-Fi hotspot, or
  just let it log headless — you don't need the dashboard open while driving.
- Headless logging only (no dashboard): add `--no-dashboard`.
- When you're back, your capture is in `~/warscan-logs/warscan.wiglecsv`.
- Copy it to your computer and upload at https://wigle.net/upload — it's already in
  WiGLE's format.
  ```bash
  scp ops@warscan.local:~/warscan-logs/warscan.wiglecsv .
  ```

---

## 10. (Optional) Make it auto-start on boot

So it runs whenever the Pi powers up (great for a car build). Create a service:

```bash
sudo tee /etc/systemd/system/warscan.service >/dev/null <<'UNIT'
[Unit]
Description=warscan wardriver
After=network.target gpsd.service

[Service]
ExecStart=/usr/bin/python3 /home/ops/warscan/warscan.py -i wlan1
Restart=on-failure
User=root

[Install]
WantedBy=multi-user.target
UNIT

sudo systemctl daemon-reload
sudo systemctl enable --now warscan
```
Check it: `systemctl status warscan`. Logs: `journalctl -u warscan -f`.
Dashboard is at `http://<pi-ip>:5051` as before.

---

## 11. Troubleshooting

**Dashboard says Flask not installed (but you installed it):** you installed it for
your user, not root. warscan runs as root. Fix: `sudo apt install -y python3-flask`.

**Map / cards are blank:** hard-refresh the browser (Ctrl-Shift-R) to drop a cached
page. Confirm data with `curl http://localhost:5051/api/stats` on the Pi — if it
shows networks, it's a browser cache issue.

**"NO FIX" / nothing on the map:** GPS can't see the sky. Move the antenna outside
and wait. Networks are still logged; they just can't be placed without a fix. Check
with `cgps -s` (want 4+ satellites *used*).

**Pi keeps dropping off the network while scanning:** you're scanning your uplink
adapter. Use Ethernet for the uplink, or scan with the second adapter (`-i wlan1`).
warscan refuses to scan the detected uplink by default.

**`iw scan` says "Device or resource busy":** something else is already scanning on
that interface (often another warscan still running). Stop it first:
`sudo pkill -f warscan.py`.

**Logs end up in /root:** only happens if you override `--outdir` under sudo.
By default warscan puts them in your home (`~/warscan-logs`) and chowns them to you.

---

## Command cheat-sheet

```bash
# full run (scan + GPS + dashboard), auto everything
sudo python3 ~/warscan/warscan.py

# pick the scanning adapter
sudo python3 ~/warscan/warscan.py -i wlan1

# read a specific GPS directly (any NMEA receiver), custom baud
sudo python3 ~/warscan/warscan.py --gps /dev/ttyUSB0 --baud 4800

# headless (log only, no web UI)
sudo python3 ~/warscan/warscan.py --no-dashboard

# just serve the map from what you've already captured
python3 ~/warscan/warscan.py --import-only

# check GPS fix
cgps -s

# stop everything
sudo pkill -f warscan.py
```
