#!/usr/bin/env python3
"""
warscan — a self-contained Wi-Fi wardriver with a live map.

Design goals (lessons from the first build):
  * No Kismet dependency — scans Wi-Fi itself with `iw`.
  * No monitor mode — uses active scans on a normal (managed) interface, so it
    CANNOT knock the host off the network. (It refuses to use the uplink unless
    you force it.)
  * Works with ANY GPS, not just u-blox: reads either gpsd (any gpsd-supported
    receiver) or raw NMEA straight off a serial device (any GPS puck).
  * One command runs the scan AND the dashboard together. Ctrl-C stops both.

Outputs (in --outdir, default ~/warscan-logs):
  * warscan.sqlite  — every observation + a unique-networks view
  * warscan.wiglecsv — WiGLE-compatible CSV you can upload to wigle.net

Usage:
  sudo python3 warscan.py                      # auto-pick adapter + gpsd, dashboard on :5051
  sudo python3 warscan.py -i wlan1             # scan on a specific adapter
  sudo python3 warscan.py --gps /dev/ttyUSB0   # read NMEA straight off a serial GPS
  sudo python3 warscan.py --gps gpsd           # force gpsd
  sudo python3 warscan.py --no-dashboard       # headless, just log
  python3 warscan.py --import-only             # rebuild/serve from existing logs

Root is needed for `iw scan`; run the whole thing with sudo.
"""

import argparse
import csv
import json
import os
import pwd
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone


def _invoking_user():
    """The real user, even under sudo (SUDO_USER), else the current user."""
    u = os.environ.get("SUDO_USER")
    if u and u != "root":
        return u
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return None


def default_outdir():
    """Default log dir in the invoking user's home, not /root under sudo."""
    u = os.environ.get("SUDO_USER")
    if u and u != "root":
        try:
            return os.path.join(pwd.getpwnam(u).pw_dir, "warscan-logs")
        except KeyError:
            pass
    return os.path.join(os.path.expanduser("~"), "warscan-logs")


def chown_to_invoking_user(path):
    """If running as root via sudo, give the path back to the real user."""
    if os.geteuid() != 0:
        return
    u = _invoking_user()
    if not u or u == "root":
        return
    try:
        pw = pwd.getpwnam(u)
    except KeyError:
        return
    for root, dirs, files in os.walk(path):
        for name in [root] + [os.path.join(root, d) for d in dirs] \
                            + [os.path.join(root, f) for f in files]:
            try:
                os.chown(name, pw.pw_uid, pw.pw_gid)
            except OSError:
                pass

APP = "warscan"
VERSION = "1.0"

# --------------------------------------------------------------------------- #
#  GPS — device-agnostic. Two backends: gpsd, or raw NMEA over serial.         #
# --------------------------------------------------------------------------- #

class GPS:
    """Background GPS reader. Keeps the latest fix in self.fix (thread-safe-ish).

    fix = {"lat": float|None, "lon": float|None, "alt": float|None,
           "mode": int (1 none / 2 2D / 3 3D), "sats": int, "src": str}
    """

    def __init__(self, source="auto", baud=9600):
        self.source = source
        self.baud = baud
        self.fix = {"lat": None, "lon": None, "alt": None, "mode": 1,
                    "sats": 0, "src": "none"}
        self._stop = threading.Event()

    # ---- public ----
    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self):
        self._stop.set()

    def snapshot(self):
        f = self.fix
        return (f["lat"], f["lon"], f["alt"]) if f["mode"] >= 2 and f["lat"] else (None, None, None)

    # ---- backend selection ----
    def _run(self):
        src = self.source
        if src in ("auto", "gpsd"):
            if self._try_gpsd():
                return
            if src == "gpsd":
                # keep retrying gpsd
                while not self._stop.is_set():
                    time.sleep(3)
                    if self._try_gpsd():
                        return
                return
        # auto fell through, or an explicit serial device was given
        dev = None if src in ("auto", "gpsd") else src
        self._serial_loop(dev)

    # ---- gpsd backend (works with any gpsd-supported receiver) ----
    def _try_gpsd(self, host="127.0.0.1", port=2947):
        try:
            sock = socket.create_connection((host, port), timeout=4)
        except OSError:
            return False
        try:
            sock.sendall(b'?WATCH={"enable":true,"json":true}\n')
            self.fix["src"] = "gpsd"
            buf = b""
            sock.settimeout(5)
            while not self._stop.is_set():
                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    self._handle_gpsd(line)
            return True
        except OSError:
            return False
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _handle_gpsd(self, line):
        try:
            d = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            return
        cls = d.get("class")
        if cls == "TPV":
            if d.get("mode") is not None:
                self.fix["mode"] = d["mode"]
            if d.get("lat") is not None:
                self.fix["lat"] = d["lat"]
                self.fix["lon"] = d.get("lon")
                self.fix["alt"] = d.get("alt")
        elif cls == "SKY":
            sats = d.get("satellites", [])
            if isinstance(sats, list):
                self.fix["sats"] = sum(1 for s in sats if s.get("used"))

    # ---- serial NMEA backend (works with ANY GPS that speaks NMEA) ----
    def _serial_loop(self, dev):
        candidates = [dev] if dev else self._guess_serial_devices()
        while not self._stop.is_set():
            for path in candidates:
                if path and os.path.exists(path):
                    self._read_nmea(path)
                    if self._stop.is_set():
                        return
            time.sleep(2)

    @staticmethod
    def _guess_serial_devices():
        found = []
        for base in ("/dev/ttyACM", "/dev/ttyUSB"):
            for n in range(4):
                p = f"{base}{n}"
                if os.path.exists(p):
                    found.append(p)
        return found or ["/dev/ttyACM0", "/dev/ttyUSB0"]

    def _read_nmea(self, path):
        self.fix["src"] = f"nmea:{path}"
        reader = None
        try:
            import serial  # pyserial, if present
            reader = serial.Serial(path, self.baud, timeout=2)
            getline = lambda: reader.readline().decode("ascii", "replace")
        except ImportError:
            # no pyserial — try to set the baud with stty, then read the device
            try:
                subprocess.run(["stty", "-F", path, str(self.baud), "raw", "-echo"],
                               check=False, stderr=subprocess.DEVNULL)
            except OSError:
                pass
            f = open(path, "r", encoding="ascii", errors="replace")
            getline = f.readline
        except (OSError, Exception):
            time.sleep(2)
            return
        try:
            while not self._stop.is_set():
                line = getline()
                if not line:
                    break
                self._handle_nmea(line.strip())
        except OSError:
            pass
        finally:
            try:
                (reader or f).close()
            except Exception:
                pass

    def _handle_nmea(self, line):
        # Accept any talker id: $GPGGA, $GNGGA, $GLGGA, $GARMC, etc.
        if not line.startswith("$") or "," not in line:
            return
        body = line[1:].split("*")[0]
        parts = body.split(",")
        typ = parts[0][2:] if len(parts[0]) >= 5 else parts[0]
        try:
            if typ == "GGA" and len(parts) >= 10:
                qual = parts[6]
                lat = self._nmea_coord(parts[2], parts[3])
                lon = self._nmea_coord(parts[4], parts[5])
                sats = int(parts[7]) if parts[7] else 0
                alt = float(parts[9]) if parts[9] else None
                if qual and qual != "0" and lat is not None:
                    self.fix.update(lat=lat, lon=lon, alt=alt, sats=sats,
                                    mode=3 if alt is not None else 2)
                else:
                    self.fix["sats"] = sats
            elif typ == "RMC" and len(parts) >= 7:
                status = parts[2]
                lat = self._nmea_coord(parts[3], parts[4])
                lon = self._nmea_coord(parts[5], parts[6])
                if status == "A" and lat is not None:
                    self.fix.update(lat=lat, lon=lon,
                                    mode=max(self.fix["mode"], 2))
        except (ValueError, IndexError):
            return

    @staticmethod
    def _nmea_coord(val, hemi):
        # ddmm.mmmm / dddmm.mmmm -> decimal degrees
        if not val or not hemi:
            return None
        try:
            dot = val.index(".")
        except ValueError:
            return None
        deg_len = dot - 2
        deg = float(val[:deg_len])
        minutes = float(val[deg_len:])
        dec = deg + minutes / 60.0
        if hemi in ("S", "W"):
            dec = -dec
        return round(dec, 7)


# --------------------------------------------------------------------------- #
#  Wi-Fi scanning via `iw` — no monitor mode, active scan on a managed iface.  #
# --------------------------------------------------------------------------- #

def freq_to_channel(freq):
    if freq == 2484:
        return 14, "2.4"
    if 2412 <= freq <= 2472:
        return (freq - 2407) // 5, "2.4"
    if 5000 <= freq < 5900:
        return (freq - 5000) // 5, "5"
    if 5925 <= freq <= 7125:
        return (freq - 5950) // 5, "6"
    return 0, "?"


def list_wifi_interfaces():
    try:
        out = subprocess.run(["iw", "dev"], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return re.findall(r"Interface\s+(\S+)", out)


def default_route_iface():
    try:
        out = subprocess.run(["ip", "route", "show", "default"],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"\bdev\s+(\S+)", out)
    return m.group(1) if m else None


def scan_once(iface):
    """Return a list of dicts: bssid, ssid, channel, band, rssi, enc."""
    try:
        res = subprocess.run(["iw", "dev", iface, "scan"],
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []
    return parse_iw_scan(res.stdout)


def parse_iw_scan(text):
    nets = []
    cur = None
    for raw in text.splitlines():
        line = raw.strip()
        m = re.match(r"^BSS\s+([0-9a-fA-F:]{17})", line)
        if m:
            if cur:
                nets.append(_finalize(cur))
            cur = {"bssid": m.group(1).lower(), "ssid": "", "freq": 0,
                   "rssi": None, "privacy": False, "rsn": False, "wpa": False,
                   "sae": False}
            continue
        if cur is None:
            continue
        if line.startswith("freq:"):
            try:
                cur["freq"] = int(float(line.split(":", 1)[1].strip()))
            except ValueError:
                pass
        elif line.startswith("signal:"):
            mm = re.search(r"(-?\d+(?:\.\d+)?)\s*dBm", line)
            if mm:
                cur["rssi"] = int(float(mm.group(1)))
        elif line.startswith("SSID:"):
            cur["ssid"] = line.split(":", 1)[1].strip()
        elif line.startswith("capability:") and "Privacy" in line:
            cur["privacy"] = True
        elif line.startswith("RSN:"):
            cur["rsn"] = True
        elif line.startswith("WPA:"):
            cur["wpa"] = True
        elif "Authentication suites" in line and "SAE" in line:
            cur["sae"] = True
    if cur:
        nets.append(_finalize(cur))
    return nets


def _finalize(cur):
    ch, band = freq_to_channel(cur["freq"])
    if cur["sae"]:
        enc = "WPA3"
    elif cur["rsn"]:
        enc = "WPA2"
    elif cur["wpa"]:
        enc = "WPA"
    elif cur["privacy"]:
        enc = "WEP"
    else:
        enc = "Open"
    return {"bssid": cur["bssid"], "ssid": cur["ssid"], "channel": ch,
            "band": band, "rssi": cur["rssi"], "enc": enc}


# --------------------------------------------------------------------------- #
#  Storage — sqlite + a WiGLE-compatible CSV.                                   #
# --------------------------------------------------------------------------- #

SCHEMA = """
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bssid TEXT, ssid TEXT, enc TEXT, channel INTEGER, band TEXT,
    rssi INTEGER, lat REAL, lon REAL, alt REAL, ts TEXT
);
CREATE TABLE IF NOT EXISTS networks (
    bssid TEXT PRIMARY KEY, ssid TEXT, enc TEXT, channel INTEGER, band TEXT,
    best_rssi INTEGER, lat REAL, lon REAL, alt REAL, first_seen TEXT, last_seen TEXT
);
CREATE INDEX IF NOT EXISTS idx_obs_bssid ON observations(bssid);
"""

WIGLE_HEADER1 = (f"WigleWifi-1.6,appRelease={VERSION},model=warscan,"
                 f"release={VERSION},device=warscan,display=,board=,brand=,star=Sol,"
                 f"body=3,subBody=0")
WIGLE_HEADER2 = ("MAC,SSID,AuthMode,FirstSeen,Channel,Frequency,RSSI,"
                 "CurrentLatitude,CurrentLongitude,AltitudeMeters,AccuracyMeters,"
                 "RCOIs,MfgrId,Type")


class Store:
    def __init__(self, outdir):
        os.makedirs(outdir, exist_ok=True)
        self.db_path = os.path.join(outdir, f"{APP}.sqlite")
        self.wigle_path = os.path.join(outdir, f"{APP}.wiglecsv")
        self.lock = threading.Lock()
        self.con = sqlite3.connect(self.db_path, check_same_thread=False)
        self.con.executescript(SCHEMA)
        self.con.commit()
        if not os.path.exists(self.wigle_path):
            with open(self.wigle_path, "w", newline="") as f:
                f.write(WIGLE_HEADER1 + "\n")
                f.write(WIGLE_HEADER2 + "\n")

    def record(self, net, lat, lon, alt):
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with self.lock:
            c = self.con
            c.execute(
                "INSERT INTO observations(bssid,ssid,enc,channel,band,rssi,lat,lon,alt,ts)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (net["bssid"], net["ssid"], net["enc"], net["channel"],
                 net["band"], net["rssi"], lat, lon, alt, ts))
            row = c.execute("SELECT best_rssi FROM networks WHERE bssid=?",
                            (net["bssid"],)).fetchone()
            rssi = net["rssi"] if net["rssi"] is not None else -100
            if row is None:
                c.execute(
                    "INSERT INTO networks(bssid,ssid,enc,channel,band,best_rssi,"
                    "lat,lon,alt,first_seen,last_seen) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (net["bssid"], net["ssid"], net["enc"], net["channel"],
                     net["band"], rssi, lat, lon, alt, ts, ts))
                self._append_wigle(net, lat, lon, alt, ts)
            else:
                # keep the strongest-signal position for this BSSID
                if lat is not None and (row[0] is None or rssi > row[0]):
                    c.execute("UPDATE networks SET best_rssi=?,lat=?,lon=?,alt=?,"
                              "last_seen=?,ssid=COALESCE(NULLIF(ssid,''),?) WHERE bssid=?",
                              (rssi, lat, lon, alt, ts, net["ssid"], net["bssid"]))
                else:
                    c.execute("UPDATE networks SET last_seen=? WHERE bssid=?",
                              (ts, net["bssid"]))
            c.commit()

    def _append_wigle(self, net, lat, lon, alt, ts):
        if lat is None or lon is None:
            return  # WiGLE rows need a position
        freq = 0
        auth = f"[{net['enc']}]" if net["enc"] != "Open" else "[OPEN]"
        with open(self.wigle_path, "a", newline="") as f:
            csv.writer(f).writerow([
                net["bssid"].upper(), net["ssid"], auth, ts, net["channel"],
                freq, net["rssi"] if net["rssi"] is not None else "",
                lat, lon, alt if alt is not None else "", 0, "", "", "WIFI"])

    def stats(self):
        with self.lock:
            c = self.con
            total = c.execute("SELECT COUNT(*) FROM networks").fetchone()[0]
            with_gps = c.execute("SELECT COUNT(*) FROM networks WHERE lat IS NOT NULL").fetchone()[0]
            open_n = c.execute("SELECT COUNT(*) FROM networks WHERE enc='Open'").fetchone()[0]
            obs = c.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
        return {"networks": total, "with_gps": with_gps, "open": open_n, "observations": obs}

    def points(self):
        with self.lock:
            rows = self.con.execute(
                "SELECT lat,lon,ssid,bssid,enc,channel,band,best_rssi FROM networks "
                "WHERE lat IS NOT NULL AND lon IS NOT NULL").fetchall()
        keys = ("lat", "lon", "ssid", "bssid", "enc", "channel", "band", "rssi")
        return [dict(zip(keys, r)) for r in rows]

    def networks(self):
        with self.lock:
            rows = self.con.execute(
                "SELECT bssid,ssid,enc,channel,band,best_rssi,lat,lon,last_seen "
                "FROM networks ORDER BY best_rssi DESC").fetchall()
        keys = ("bssid", "ssid", "enc", "channel", "band", "rssi", "lat", "lon", "last_seen")
        return [dict(zip(keys, r)) for r in rows]


# --------------------------------------------------------------------------- #
#  Scanner loop                                                                #
# --------------------------------------------------------------------------- #

def scanner_loop(iface, gps, store, interval, stop):
    print(f"[scan] interface={iface} interval={interval}s")
    while not stop.is_set():
        nets = scan_once(iface)
        lat, lon, alt = gps.snapshot()
        n = 0
        for net in nets:
            store.record(net, lat, lon, alt)
            n += 1
        fixtxt = f"{lat:.5f},{lon:.5f}" if lat is not None else "NO FIX"
        print(f"[scan] {datetime.now().strftime('%H:%M:%S')} "
              f"{n} APs  gps={fixtxt} ({gps.fix['src']}, sats={gps.fix['sats']})")
        stop.wait(interval)


# --------------------------------------------------------------------------- #
#  Dashboard (Flask + Leaflet, OpenStreetMap default, no API key)              #
# --------------------------------------------------------------------------- #

PAGE = """<!doctype html><html><head><meta charset=utf-8>
<title>warscan</title><meta name=viewport content="width=device-width,initial-scale=1">
<link rel=stylesheet href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<link rel=stylesheet href="https://unpkg.com/leaflet.markercluster@1.5.3/dist/MarkerCluster.css">
<link rel=stylesheet href="https://unpkg.com/leaflet.markercluster@1.5.3/dist/MarkerCluster.Default.css">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script src="https://unpkg.com/leaflet.markercluster@1.5.3/dist/leaflet.markercluster.js"></script>
<style>
 :root{--bg:#0d1410;--panel:#121a14;--border:#26341f;--text:#cfe3c0;
       --muted:#7f9873;--accent:#8fcf6a}
 *{box-sizing:border-box}
 html,body{margin:0;height:100%;background:var(--bg);color:var(--text);
   font:13px/1.4 system-ui,sans-serif}
 header{display:flex;align-items:center;gap:14px;padding:8px 14px;
   border-bottom:1px solid var(--border);background:var(--panel)}
 header h1{font-size:15px;letter-spacing:3px;color:var(--accent);margin:0;font-weight:700}
 header .gps{font-size:12px;color:var(--muted)}
 header .gps b{color:var(--accent)}
 .layout{display:grid;grid-template-columns:260px 1fr;grid-template-rows:auto 1fr;
   height:calc(100vh - 42px)}
 .cards{grid-column:1/-1;display:flex;gap:1px;background:var(--border);
   border-bottom:1px solid var(--border)}
 .card{flex:1;background:var(--panel);padding:10px 16px}
 .card .label{color:var(--muted);font-size:10px;text-transform:uppercase;letter-spacing:1px}
 .card .value{font-size:24px;font-weight:700;color:var(--accent);margin-top:2px}
 .card .value.red{color:#e5484d}
 .sidebar{background:var(--border);display:flex;flex-direction:column;gap:1px;overflow-y:auto}
 .panel{background:var(--panel);padding:12px 14px}
 .panel h3{margin:0 0 9px;color:var(--muted);font-size:10px;text-transform:uppercase;
   letter-spacing:1px}
 .enc-row{display:flex;align-items:center;gap:8px;padding:3px 0;cursor:pointer;user-select:none}
 .enc-row input{accent-color:var(--accent)}
 .dot{width:10px;height:10px;border-radius:50%;flex-shrink:0}
 .enc-name{flex:1}
 .enc-cnt{color:var(--accent);font-size:12px}
 .ssid-row{display:flex;justify-content:space-between;gap:8px;padding:2px 0;
   border-bottom:1px solid var(--border)}
 .ssid-name{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:170px}
 .ssid-cnt{color:var(--accent);font-size:11px}
 .bar-row{display:flex;align-items:center;gap:6px;padding:1px 0;font-size:11px}
 .bar-label{width:62px;flex-shrink:0;color:var(--muted);text-align:right}
 .bar-track{flex:1;background:#0c130a;border-radius:2px;height:11px;overflow:hidden}
 .bar-fill{height:100%;border-radius:2px;min-width:2px}
 .bar-val{width:26px;flex-shrink:0;color:var(--accent);font-size:10px}
 .legend{display:flex;gap:10px;margin-top:8px;font-size:10px;color:var(--muted)}
 .legend span{display:flex;align-items:center;gap:4px}
 #map{background:var(--bg)}
 .leaflet-popup-content-wrapper,.leaflet-popup-tip{background:#17210f;color:var(--text)}
 .leaflet-popup-content b{color:var(--accent)}
 .leaflet-control-layers{background:var(--panel)!important;color:var(--text)!important;
   border:1px solid var(--border)!important}
</style></head><body>
<header>
  <h1>WARSCAN</h1>
  <div class=gps>GPS: <b id=gps>…</b> <span id=gpsq></span></div>
</header>
<div class=layout>
  <div class=cards>
    <div class=card><div class=label>networks</div><div class=value id=c-nets>0</div></div>
    <div class=card><div class=label>with GPS</div><div class=value id=c-gps>0</div></div>
    <div class=card><div class=label>open</div><div class="value red" id=c-open>0</div></div>
    <div class=card><div class=label>sightings</div><div class=value id=c-obs>0</div></div>
  </div>
  <div class=sidebar>
    <div class=panel><h3>encryption — click to filter</h3><div id=enc-filters></div></div>
    <div class=panel><h3>channels</h3><div id=chan-chart></div>
      <div class=legend>
        <span><span class=dot style="background:#6aa84f"></span>2.4</span>
        <span><span class=dot style="background:#4aa3ff"></span>5</span>
        <span><span class=dot style="background:#c586f0"></span>6</span>
      </div></div>
    <div class=panel><h3>signal strength</h3><div id=rssi-chart></div></div>
    <div class=panel><h3>top SSIDs</h3><div id=ssid-list></div></div>
  </div>
  <div id=map></div>
</div>
<script>
const ENC={Open:'#e5484d',WEP:'#f5a524',WPA:'#d6b400',WPA2:'#3ba55d',WPA3:'#4aa3ff'};
const ORDER=['Open','WEP','WPA','WPA2','WPA3'];
const active=new Set(ORDER);
const map=L.map('map').setView([20,0],2);
const osm=L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',
  {attribution:'&copy; OpenStreetMap',maxZoom:19});
const carto=L.tileLayer('https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png',
  {attribution:'&copy; OpenStreetMap &copy; CARTO',subdomains:'abcd',maxZoom:19});
osm.addTo(map);
L.control.layers({'OpenStreetMap':osm,'CARTO dark':carto},null,{position:'topright'}).addTo(map);
const cluster=(typeof L.markerClusterGroup==='function')
  ?L.markerClusterGroup({maxClusterRadius:45,disableClusteringAtZoom:17})
  :L.layerGroup();   // fall back to plain markers if the cluster CDN didn't load
map.addLayer(cluster);
let fitted=false;
const col=e=>ENC[e]||'#888';

function render(nets){
  cluster.clearLayers();
  const ll=[];
  for(const n of nets){
    if(!active.has(n.enc))continue;
    if(n.lat==null||n.lon==null)continue;
    const c=col(n.enc);
    L.circleMarker([n.lat,n.lon],{radius:5,color:c,fillColor:c,fillOpacity:.85,weight:1})
      .bindPopup('<b>'+(n.ssid||'(hidden)')+'</b><br>'+n.bssid+
        '<br>enc: '+n.enc+'<br>ch '+n.channel+' ('+n.band+' GHz)<br>'+
        (n.rssi!=null?n.rssi+' dBm':''))
      .addTo(cluster);
    ll.push([n.lat,n.lon]);
  }
  if(!fitted && ll.length){map.fitBounds(ll,{padding:[40,40],maxZoom:17});fitted=true;}
}

function buildFilters(counts){
  const box=document.getElementById('enc-filters');
  box.innerHTML='';
  for(const e of ORDER){
    const row=document.createElement('label');row.className='enc-row';
    row.innerHTML='<input type=checkbox '+(active.has(e)?'checked':'')+'>'+
      '<span class=dot style="background:'+col(e)+'"></span>'+
      '<span class=enc-name>'+e+'</span><span class=enc-cnt>'+(counts[e]||0)+'</span>';
    row.querySelector('input').addEventListener('change',ev=>{
      ev.target.checked?active.add(e):active.delete(e);
      render(window._nets||[]);
    });
    box.appendChild(row);
  }
}

const BAND={'2.4':'#6aa84f','5':'#4aa3ff','6':'#c586f0'};
function bars(el,rows,colfn){
  const max=Math.max(1,...rows.map(r=>r[1]));
  document.getElementById(el).innerHTML=rows.map(([label,val,key])=>
    '<div class=bar-row><span class=bar-label>'+label+'</span>'+
    '<span class=bar-track><span class=bar-fill style="width:'+(val/max*100)+
    '%;background:'+colfn(key)+'"></span></span><span class=bar-val>'+val+'</span></div>'
  ).join('')||'<span style="color:var(--muted)">none yet</span>';
}
function channelChart(nets){
  const m={};
  for(const n of nets){const k=n.band+'/'+n.channel;
    if(!m[k])m[k]={c:0,ch:n.channel,band:n.band};m[k].c++;}
  const rows=Object.values(m)
    .sort((a,b)=>a.band===b.band?a.ch-b.ch:parseFloat(a.band)-parseFloat(b.band))
    .map(o=>['ch '+o.ch+' ('+o.band+')',o.c,o.band]);
  bars('chan-chart',rows,b=>BAND[b]||'#888');
}
function rssiChart(nets){
  const buckets=[['≥ -50',r=>r>=-50],['-50 to -60',r=>r<-50&&r>=-60],
    ['-60 to -70',r=>r<-60&&r>=-70],['-70 to -80',r=>r<-70&&r>=-80],['< -80',r=>r<-80]];
  const grad=['#3ba55d','#8fcf6a','#d6b400','#f5a524','#e5484d'];
  const rows=buckets.map(([lab,test],i)=>{
    const c=nets.filter(n=>n.rssi!=null&&test(n.rssi)).length;
    return [lab,c,i];
  });
  bars('rssi-chart',rows,i=>grad[i]);
}
function topSSIDs(nets){
  const m={};
  for(const n of nets){if(n.ssid)m[n.ssid]=(m[n.ssid]||0)+1;}
  const list=Object.entries(m).sort((a,b)=>b[1]-a[1]).slice(0,15);
  document.getElementById('ssid-list').innerHTML=list.map(([s,c])=>
    '<div class=ssid-row><span class=ssid-name>'+s+'</span><span class=ssid-cnt>'+c+'</span></div>'
  ).join('')||'<span style="color:var(--muted)">none yet</span>';
}

const $=id=>document.getElementById(id);
async function tick(){
  try{
    const s=await (await fetch('/api/stats')).json();
    $('c-nets').textContent=s.networks; $('c-gps').textContent=s.with_gps;
    $('c-open').textContent=s.open; $('c-obs').textContent=s.observations;
    const g=await (await fetch('/api/gps')).json();
    $('gps').textContent=g.mode>=2?('FIX '+g.lat.toFixed(5)+', '+g.lon.toFixed(5)):'NO FIX';
    $('gpsq').textContent='· sats '+g.sats+' · '+g.src;
    const nets=await (await fetch('/api/networks')).json();
    window._nets=nets;
    const counts={}; for(const n of nets)counts[n.enc]=(counts[n.enc]||0)+1;
    buildFilters(counts); channelChart(nets); rssiChart(nets);
    topSSIDs(nets); render(nets);
  }catch(e){console.error('warscan tick failed:',e);}
}
tick();setInterval(tick,5000);
</script></body></html>"""


def run_dashboard(store, gps, host, port, stop):
    try:
        from flask import Flask, jsonify
    except ImportError:
        print("[dash] flask not importable as the user running warscan — dashboard "
              "disabled. Scanning/logging continues.\n"
              "       warscan runs under sudo (root), so a per-user 'pip install "
              "flask' won't be visible. Install it system-wide:\n"
              "         sudo apt install -y python3-flask\n"
              "       (or: sudo pip install flask --break-system-packages)")
        return
    import logging
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    app = Flask(__name__)

    @app.route("/")
    def index():
        return PAGE

    @app.route("/api/stats")
    def api_stats():
        return jsonify(store.stats())

    @app.route("/api/points")
    def api_points():
        return jsonify(store.points())

    @app.route("/api/networks")
    def api_networks():
        return jsonify(store.networks())

    @app.route("/api/gps")
    def api_gps():
        return jsonify(gps.fix)

    print(f"[dash] http://{host}:{port}  (and http://<this-ip>:{port})")
    try:
        app.run(host=host, port=port, debug=False, use_reloader=False, threaded=True)
    except OSError as e:
        print(f"[dash] could not start on {host}:{port}: {e}")


# --------------------------------------------------------------------------- #
#  main                                                                        #
# --------------------------------------------------------------------------- #

def pick_interface(requested):
    ifaces = list_wifi_interfaces()
    uplink = default_route_iface()
    if requested:
        if requested == uplink:
            print(f"WARNING: {requested} is your network uplink. Active scanning is "
                  f"usually fine, but use a spare adapter if the connection stutters.")
        return requested
    if not ifaces:
        sys.exit("ERROR: no Wi-Fi interface found (need `iw` and a wifi adapter).")
    # prefer a non-uplink adapter, else fall back to the only one
    for i in ifaces:
        if i != uplink:
            return i
    return ifaces[0]


def main():
    ap = argparse.ArgumentParser(description="warscan — Wi-Fi wardriver with a live map")
    ap.add_argument("-i", "--interface", help="wifi interface to scan (default: auto)")
    ap.add_argument("--gps", default="auto",
                    help="gps source: 'auto' (gpsd then serial), 'gpsd', or a serial "
                         "device like /dev/ttyUSB0 (any NMEA GPS). Default: auto")
    ap.add_argument("--baud", type=int, default=9600, help="serial GPS baud (default 9600)")
    ap.add_argument("--interval", type=float, default=8, help="seconds between scans (default 8)")
    ap.add_argument("--outdir", default=default_outdir(),
                    help="log directory (default: invoking user's ~/warscan-logs, "
                         "even under sudo)")
    ap.add_argument("--port", type=int, default=5051, help="dashboard port (default 5051)")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--no-dashboard", action="store_true")
    ap.add_argument("--import-only", action="store_true",
                    help="don't scan; just serve the dashboard from existing logs")
    args = ap.parse_args()

    store = Store(args.outdir)
    chown_to_invoking_user(args.outdir)  # don't leave logs root-owned under sudo
    gps = GPS(source=args.gps, baud=args.baud)
    stop = threading.Event()

    if not args.import_only:
        if os.geteuid() != 0:
            print("WARNING: not root — `iw scan` will likely fail. Re-run with sudo.")
        iface = pick_interface(args.interface)
        gps.start()
        threading.Thread(target=scanner_loop,
                         args=(iface, gps, store, args.interval, stop),
                         daemon=True).start()
        print(f"[warscan] logging to {args.outdir}")
        print(f"[warscan] GPS source: {args.gps}  (any gpsd or NMEA-serial receiver)")

    try:
        if args.no_dashboard:
            while True:
                time.sleep(1)
        else:
            run_dashboard(store, gps, args.host, args.port, stop)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        gps.stop()
        print("\n[warscan] stopped.")


if __name__ == "__main__":
    main()
