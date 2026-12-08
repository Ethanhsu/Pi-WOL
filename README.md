# Pi-WOL

Lightweight Wake-on-LAN (WOL) toolbar app and device manager for Raspberry Pi OS.

## Features
- **Toolbar integration:** Accessible from both the top-left `lxpanel-pi` launchbar and the top-right system tray (auto-starts on login).
- **One-click wake:** Left-click or right-click the tray icon to wake any saved device (or all devices) without opening a window.
- **LAN Scanner:** Discovers devices on the local subnet (`ip neigh` + parallel ping sweep + reverse DNS) to auto-fill hostname, IP, and MAC address.
- **Reliable online status detection:** Checks device status via ICMP ping, TCP port probe fallback (for Windows Firewall hosts blocking ping), and active ARP `REACHABLE` state. Automatically polls after waking a device.
- **Multi-interface aware:** Sends standard UDP magic packets to both the auto-detected LAN subnet broadcast address (ignoring VPN/virtual interfaces such as `tailscale0`, `docker*`, etc.) and `255.255.255.255`.
- **CLI mode:** Wake devices from scripts or terminal via `pi-wol --wake "Device Name"` or `pi-wol --wake AA:BB:CC:DD:EE:FF`.

## Requirements
- Raspberry Pi OS (Debian 12/13) with Python 3 and PyQt5 (`python3-pyqt5`)

## Installation

```bash
git clone https://github.com/Ethanhsu/Pi-WOL.git
cd Pi-WOL
chmod +x install.sh
./install.sh
```

Then start the tray applet (or log out and back in):

```bash
~/.local/bin/pi-wol --tray &
```

## Usage
- **Toolbar launcher (top-left):** Click the **Pi-WOL** icon to open the Device Manager & LAN Scanner.
- **System tray (top-right):** Click the **Pi-WOL** icon for a one-click wake menu.
- **CLI:**
  ```bash
  ~/.local/bin/pi-wol --wake "My PC"
  ~/.local/bin/pi-wol --wake AA:BB:CC:DD:EE:FF --port 9
  ```

Device list is stored in `~/.config/pi-wol/devices.json`.
