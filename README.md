# warscan

A small, self-contained Wi-Fi wardriver with a live map. One Python file, no
Kismet, **no monitor mode**, and it reads **any** GPS — not just u-blox.

**Building one from scratch on a Raspberry Pi 4?** See the full step-by-step guide,
including flashing the SD card: [docs/BUILD.md](docs/BUILD.md).

## Why it's different from the first build

- **No Kismet.** It scans Wi-Fi itself with `iw dev <iface> scan` (active scan).
- **No monitor mode**, so it can't knock the host off the network. It also
  refuses to use the uplink interface by default.
- **Any GPS.** Two device-agnostic backends:
  - **gpsd** — anything gpsd supports.
  - **raw NMEA over serial** — any GPS puck that outputs standard NMEA
    (`$GPGGA`/`$GNRMC`/…), u-blox or not, with or without `pyserial`.
- **One command** runs the scan *and* the dashboard together.

## Install

```bash
sudo apt install -y iw gpsd gpsd-clients python3-flask   # Debian/Pi
# pyserial is optional (serial GPS works without it via stty): pip install pyserial
```

> **Install Flask system-wide, not per-user.** warscan needs root for `iw scan`,
> so it runs under `sudo` (as root). A per-user `pip install flask` lands in
> `~/.local/...` and is invisible to root, so the dashboard would report Flask
> missing. Use the system package above (`sudo apt install python3-flask`), or
> `sudo pip install flask --break-system-packages`.

## Run

```bash
sudo python3 warscan.py                     # auto-pick adapter + GPS, dashboard :5051
sudo python3 warscan.py -i wlan1            # scan on a specific adapter
sudo python3 warscan.py --gps /dev/ttyUSB0 # read NMEA straight off a serial GPS
sudo python3 warscan.py --gps gpsd          # force gpsd
sudo python3 warscan.py --no-dashboard      # headless logging only
python3  warscan.py --import-only           # just serve the map from existing logs
```

Open **http://<host-ip>:5051**. Ctrl-C stops everything.

`iw scan` needs root, so run it with `sudo`.

## GPS sources explained

- `--gps auto` (default): try gpsd on `127.0.0.1:2947`; if that's not running,
  fall back to reading NMEA from `/dev/ttyACM*` / `/dev/ttyUSB*`.
- `--gps gpsd`: use gpsd only (keeps retrying until it's up).
- `--gps /dev/ttyUSB0` (or any path): read NMEA directly from that serial
  device. Set the baud with `--baud` (default 9600).

A network is only written to the map/WiGLE CSV once it has a GPS fix.

## Output (`~/warscan-logs/`)

- `warscan.sqlite` — all observations + a unique-networks table
- `warscan.wiglecsv` — upload straight to [wigle.net](https://wigle.net)

## Options

| flag | meaning | default |
|------|---------|---------|
| `-i, --interface` | wifi adapter to scan | auto (non-uplink) |
| `--gps` | `auto` / `gpsd` / serial device path | `auto` |
| `--baud` | serial GPS baud rate | 9600 |
| `--interval` | seconds between scans | 8 |
| `--port` | dashboard port | 5051 |
| `--outdir` | log directory | `~/warscan-logs` |
| `--no-dashboard` | log only, no web UI | off |
| `--import-only` | serve existing logs, don't scan | off |

## Notes & limits

- Active scanning sees **access points**, not clients (that's fine for mapping).
- Scanning briefly tunes the radio across channels; on your uplink adapter that
  can cause a short stutter — use a spare adapter for a smooth connection.
- Legal/ethical: this is **passive mapping** of APs that already broadcast.
  Map your own area; don't connect to or attack anything.
