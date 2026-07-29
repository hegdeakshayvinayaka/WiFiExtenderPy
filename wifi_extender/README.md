# WiFi Extender 📶

Turn a laptop (or desktop with a Wi-Fi card) into a **software Wi-Fi
extender / repeater**. The machine stays connected to your existing router and
re-broadcasts internet access as a brand-new hotspot that phones, TVs and other
laptops can join.

```
Internet
    │
Existing Wi-Fi Router
    │  (uplink)
    ▼
┌─────────────────────────────┐
│  This machine (WiFi Extender)│
│  • connected to router       │
│  • runs a software AP        │
│  • NAT / ICS shares internet │
└─────────────────────────────┘
    │  (new hotspot SSID)
    ▼
Phone / TV / Laptop / IoT
```

It automatically detects your operating system, adapters and hotspot
capabilities, then picks the **best supported backend** for your platform. When
true Wi-Fi-to-Wi-Fi repeating is not possible (a common OS/driver limitation),
it says so clearly and falls back to the closest supported method instead of
failing silently.

---

## ✨ Features

| Area | What you get |
|------|--------------|
| **Detection** | OS, Wi-Fi & Ethernet adapters, hosted-network / mobile-hotspot / ICS capability, current uplink SSID + signal |
| **Hotspot** | Configurable SSID, password, channel, band (2.4/5 GHz), WPA2/WPA3/open, hidden SSID |
| **Sharing** | Windows ICS, Linux `iptables`/`nftables` NAT, macOS guidance |
| **GUI** | PyQt6, dark theme, Start/Stop, stat tiles, **live bandwidth graph** |
| **Monitoring** | Upload/download speed, connected-client count, uplink signal, ping/internet-availability, latency |
| **Devices** | Live table of connected clients — hostname, MAC, IP |
| **Advanced** | QR code for hotspot credentials, auto-start on boot, minimise to system tray, rotating logs, settings persistence, multiple profiles, auto-reconnect option |
| **Engineering** | Python 3.12+, full type hints, OOP + modular backends, thread-safe, extensive comments, graceful teardown |

---

## 🏗️ Architecture

The app is split into single-responsibility modules. The GUI only orchestrates;
all platform logic lives behind small abstract contracts so a new OS/back-end
can be added without touching the UI.

```
                         ┌───────────┐
                         │  main.py  │  entry point / CLI (--report)
                         └─────┬─────┘
                               │
                         ┌─────▼─────┐
                         │  gui.py   │  PyQt6 window, tray, dark theme,
                         │           │  live graph, tables, settings
                         └─────┬─────┘
        ┌───────────────┬──────┼───────────────┬───────────────┐
        │               │      │               │               │
  ┌─────▼─────┐  ┌──────▼────┐ │        ┌───────▼──────┐ ┌──────▼─────┐
  │ config.py │  │ monitor.py│ │        │  network.py  │ │   qr.py    │
  │ profiles, │  │ throughput│ │        │ OS/adapter/  │ │ WIFI: QR   │
  │ settings  │  │ ping, RSSI│ │        │ capability   │ │ payloads   │
  └───────────┘  └───────────┘ │        │ detection    │ └────────────┘
                               │        └──────────────┘
                     ┌─────────▼──────────┐
                     │    hotspot.py      │  HotspotController selects a backend:
                     │ ┌────────────────┐ │   Windows: MobileHotspot | HostedNetwork
                     │ │ HotspotBackend │ │   Linux:   nmcli        | hostapd+dnsmasq
                     │ └────────────────┘ │   macOS:   InternetSharing (guided)
                     └─────────┬──────────┘
                     ┌─────────▼──────────┐
                     │    sharing.py      │  SharingBackend:
                     │ ┌────────────────┐ │   Windows: ICS (HNetCfg COM)
                     │ │ SharingBackend │ │   Linux:   nftables / iptables NAT
                     │ └────────────────┘ │   macOS:   guided (GUI-only)
                     └─────────┬──────────┘
                     ┌─────────▼──────────┐
                     │     utils.py       │  logging, subprocess runner,
                     │                    │  privilege/platform helpers
                     └────────────────────┘
```

### Backend selection logic

| Platform | Preferred | Fallback | Internet sharing |
|----------|-----------|----------|------------------|
| **Windows** | Mobile Hotspot (WinRT tethering) | `netsh` hosted network *(if the driver supports it)* | Handled by Mobile Hotspot; ICS for hosted network |
| **Linux** | NetworkManager (`nmcli`, `ipv4.method shared`) | `hostapd` + `dnsmasq` | Built into nmcli; `nftables`/`iptables` NAT for hostapd |
| **macOS** | Built-in Internet Sharing *(guided)* | — | GUI-only; app explains the exact steps |

---

## 📁 Project structure

```
wifi_extender/
├── main.py            # entry point + --report CLI
├── gui.py             # PyQt6 GUI, dark theme, tray, live graph
├── hotspot.py         # HotspotController + per-OS AP backends
├── sharing.py         # ICS / NAT internet-sharing backends
├── network.py         # OS, adapter and capability detection (read-only)
├── monitor.py         # threaded traffic/ping/signal/client sampler
├── config.py          # settings + multi-profile persistence (JSON)
├── utils.py           # logging, safe subprocess runner, helpers
├── qr.py              # Wi-Fi credential QR-code generation
├── requirements.txt
├── README.md
└── assets/
```

---

## 🚀 Installation

### 1. Prerequisites

- **Python 3.12 or newer** (`python --version`).
- A Wi-Fi adapter that supports **AP / hosted-network mode** (most do; the app
  tells you if yours does not).
- **Administrator / root privileges** to create a hotspot and configure NAT/ICS.

### 2. Get the code & create a virtual environment

```bash
cd wifi_extender
python -m venv .venv
```

Activate it:

```bash
# Windows (PowerShell)
.venv\Scripts\Activate.ps1

# Linux / macOS
source .venv/bin/activate
```

### 3. Install dependencies

```bash
pip install -r requirements.txt
```

### 4. Platform-specific setup

<details>
<summary><b>Windows</b></summary>

- No extra system packages needed. `pywin32` (ICS) and `winrt` (Mobile Hotspot)
  install from `requirements.txt`.
- If `pip` cannot find `winrt` for your Python version, install the modern
  package instead: `pip install winsdk`.
- **Run elevated:** right-click your terminal → *Run as administrator*.
- Make sure Wi-Fi is on and you are connected to your router before starting.
</details>

<details>
<summary><b>Linux</b></summary>

Install the AP/DHCP tooling your chosen path needs:

```bash
# Debian / Ubuntu
sudo apt install network-manager hostapd dnsmasq iw nftables

# Fedora
sudo dnf install NetworkManager hostapd dnsmasq iw nftables
```

- The **NetworkManager (nmcli)** path is preferred and needs no manual NAT.
- For the **hostapd** path, the interface must not be managed by NetworkManager:
  `sudo nmcli device set <iface> managed no`.
- Run the app with `sudo` (or as root) so it can bind the AP and configure NAT.
</details>

<details>
<summary><b>macOS</b></summary>

- macOS **cannot** create a Wi-Fi hotspot programmatically, and it cannot share
  a Wi-Fi uplink over the same Wi-Fi radio (an Apple restriction — the app never
  attempts unsupported kernel changes).
- Use a **wired** uplink (Ethernet/USB/Thunderbolt, or an iPhone over USB), then
  the app guides you through **System Settings → General → Sharing → Internet
  Sharing** to broadcast Wi-Fi. Detection, monitoring and the GUI all still work.
</details>

---

## ▶️ Usage

Launch the GUI:

```bash
python main.py
```

1. Open **Settings** to set your SSID, password, band, channel and security, or
   pick/create a **profile**.
2. Click **Start Hotspot**. The status turns green when it is broadcasting.
3. Scan the **QR code** on the Dashboard with a phone to join instantly.
4. Watch live **upload/download**, **connected devices**, **signal** and
   **internet availability**. Click **Stop Hotspot** when done.

### Headless capability check (no GUI)

Great for troubleshooting or running on a server:

```bash
python main.py --report
```

```
==================================================================
 WiFi Extender — system report (windows)
==================================================================
 Administrator/root : yes
 Wi-Fi adapters:
   - Wi-Fi (up=True, ip=192.168.1.24)
 ...
 Capabilities:
   [N/A] hosted_network: Driver reports hosted network NOT supported ...
   [OK ] mobile_hotspot: Windows Mobile Hotspot ... recommended path ...
==================================================================
```

Add `-v` / `--verbose` to any invocation for debug logging.

---

## ⚙️ Configuration & data locations

Settings, profiles and logs live in a per-user directory:

| Platform | Location |
|----------|----------|
| Windows  | `%APPDATA%\WiFiExtender\` |
| macOS    | `~/Library/Application Support/WiFiExtender/` |
| Linux    | `~/.config/WiFiExtender/` |

- `config.json` — global settings + all hotspot profiles.
- `wifiextender.log` — rotating log (5 × 1 MB).

---

## 🧪 Testing

Because creating a real hotspot mutates system state and needs elevation, test
in layers from safe to privileged:

**1. Import & syntax (safe, no privileges)**

```bash
python -m py_compile *.py
python -c "import utils, config, network, hotspot, sharing, monitor, qr"
```

**2. Detection only (safe, read-only)**

```bash
python main.py --report
```
Confirm your Wi-Fi/Ethernet adapters and capabilities are listed correctly.

**3. QR generation (safe)**

```bash
python -c "from config import HotspotProfile; from qr import save_qr; \
save_qr(HotspotProfile(ssid='Test', password='test12345'), 'assets/wifi-qr.png')"
```
Open `assets/wifi-qr.png` and scan it — your phone should offer to join `Test`.

**4. GUI without hotspot (safe)**

```bash
python main.py
```
The window, dark theme, live graph, System tab and Logs tab all work without
starting a hotspot.

**5. Full hotspot (requires elevation)**

Run elevated (`sudo` / *Run as administrator*), click **Start Hotspot**, then
from a phone:
- The SSID appears in the Wi-Fi list.
- Joining works and the phone gets internet.
- The device shows up in the **Devices** table.
- **Stop Hotspot** cleanly removes the network and restores NAT/ICS.

**6. Cleanup verification (Linux)**

```bash
sysctl net.ipv4.ip_forward     # should return to its original value
sudo nft list ruleset          # the wifi_extender_nat table should be gone
nmcli connection show          # no leftover 'wifi-extender-hotspot'
```

---

## 🛠️ Troubleshooting

| Symptom | Likely cause & fix |
|---------|--------------------|
| *"Hosted network NOT supported"* on Windows | Normal on modern drivers — the app uses **Mobile Hotspot** instead. Ensure Wi-Fi is on. |
| Mobile Hotspot fails to start | You must have an **active internet connection profile** and Wi-Fi enabled. Run elevated. |
| Linux `hostapd exited immediately` | Driver lacks AP mode, or NM owns the interface: `sudo nmcli device set <iface> managed no`. |
| Clients connect but have no internet | Sharing/NAT not active — check the Logs tab; on Windows verify the adapter's *Sharing* tab; on Linux confirm `ip_forward=1`. |
| WPA3 hotspot won't start | Many drivers don't support `sae` in AP mode — switch the profile to **WPA2**. |
| `winrt` won't install | Use `pip install winsdk` (the renamed package) for newer Python versions. |

---

## ⚠️ Limitations & honesty

- A **single Wi-Fi radio** acting as both client and AP simultaneously depends on
  driver support; some adapters cannot do it. The app detects and reports this.
- **macOS** does not permit scripted Wi-Fi hotspots or Wi-Fi→Wi-Fi sharing; the
  app explains the supported wired-uplink path rather than pretending.
- Creating hotspots and editing firewall/NAT rules requires **elevation** — this
  is by design and cannot be avoided.

---

## 📄 License

Provided as-is for educational and personal use. Review your local regulations
and network policies before re-broadcasting an internet connection.
