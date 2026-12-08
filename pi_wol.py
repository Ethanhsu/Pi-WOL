#!/usr/bin/env python3
"""
Pi-WOL: Lightweight Wake-on-LAN toolbar & device manager for Raspberry Pi OS.
"""

import argparse
import concurrent.futures
import errno
import ipaddress
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PyQt5.QtCore import QObject, QThread, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QCursor, QFont, QIcon
from PyQt5.QtNetwork import QLocalServer, QLocalSocket
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QAction,
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QStatusBar,
    QSystemTrayIcon,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

APP_NAME = "Pi-WOL"
IPC_SERVER_NAME = "pi-wol-single-instance-ipc"
CONFIG_DIR = Path.home() / ".config" / "pi-wol"
CONFIG_FILE = CONFIG_DIR / "devices.json"
SCRIPT_DIR = Path(__file__).resolve().parent
ICON_CANDIDATES = [
    SCRIPT_DIR / "pi-wol.png",
    Path.home() / ".local" / "share" / "icons" / "hicolor" / "64x64" / "apps" / "pi-wol.png",
    SCRIPT_DIR / "pi-wol.svg",
    Path.home() / ".local" / "share" / "icons" / "hicolor" / "scalable" / "apps" / "pi-wol.svg",
]

MAC_RE = re.compile(r"^[0-9A-Fa-f]{12}$")


# ---------------------------------------------------------------------------
# Wake-on-LAN & Network Utilities
# ---------------------------------------------------------------------------

def normalize_mac(mac: str) -> str:
    """Validate and format a MAC address as AA:BB:CC:DD:EE:FF."""
    cleaned = re.sub(r"[^0-9A-Fa-f]", "", mac.strip())
    if not MAC_RE.match(cleaned):
        raise ValueError(f"Invalid MAC address: {mac!r}")
    return ":".join(cleaned[i : i + 2].upper() for i in range(0, 12, 2))


def detect_lan_interfaces() -> List[Dict[str, str]]:
    """Return active IPv4 LAN interfaces with their IP, CIDR, and broadcast address."""
    interfaces: List[Dict[str, str]] = []
    try:
        out = subprocess.check_output(
            ["ip", "-4", "-o", "addr", "show", "scope", "global"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return interfaces

    skip_prefixes = ("lo", "tailscale", "docker", "br-", "veth", "virbr", "wg", "tun", "tap")
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        iface = parts[1]
        if iface.startswith(skip_prefixes):
            continue
        cidr = parts[3]
        brd = ""
        if "brd" in parts:
            idx = parts.index("brd")
            if idx + 1 < len(parts):
                brd = parts[idx + 1]
        try:
            net = ipaddress.IPv4Interface(cidr)
            if not brd:
                brd = str(net.network.broadcast_address)
            interfaces.append(
                {
                    "iface": iface,
                    "ip": str(net.ip),
                    "network": str(net.network),
                    "broadcast": brd,
                }
            )
        except ValueError:
            continue
    return interfaces


def default_broadcast_ip() -> str:
    ifaces = detect_lan_interfaces()
    if ifaces:
        return ifaces[0]["broadcast"]
    return "255.255.255.255"


def send_wol_packet(mac: str, broadcast: str = "", port: int = 9, count: int = 3) -> List[str]:
    """Send Wake-on-LAN magic packets via UDP broadcast. Returns targets sent to."""
    norm_mac = normalize_mac(mac)
    mac_bytes = bytes.fromhex(norm_mac.replace(":", ""))
    magic_packet = b"\xff" * 6 + mac_bytes * 16

    targets: List[str] = []
    if broadcast and broadcast.strip():
        targets.append(broadcast.strip())
    else:
        for info in detect_lan_interfaces():
            if info["broadcast"] not in targets:
                targets.append(info["broadcast"])
    if "255.255.255.255" not in targets:
        targets.append("255.255.255.255")

    sent_targets: List[str] = []
    last_err: Optional[Exception] = None

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for target in targets:
            try:
                for i in range(count):
                    sock.sendto(magic_packet, (target, int(port)))
                    if i < count - 1:
                        time.sleep(0.03)
                sent_targets.append(f"{target}:{port}")
            except OSError as exc:
                last_err = exc

    if not sent_targets:
        raise RuntimeError(f"Failed to send WOL packet: {last_err}")
    return sent_targets


def ping_host(ip: str, timeout_sec: int = 1) -> bool:
    """Return True if host responds to a single ICMP echo."""
    if not ip or not ip.strip():
        return False
    try:
        res = subprocess.run(
            ["ping", "-c", "1", "-W", str(timeout_sec), ip.strip()],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout_sec + 1.5,
        )
        return res.returncode == 0
    except Exception:
        return False


def tcp_probe_host(
    ip: str,
    ports: Tuple[int, ...] = (445, 135, 139, 3389, 5357, 80, 443, 22, 5000, 5001),
    timeout_sec: float = 0.35,
) -> bool:
    """Return True if host accepts or actively refuses (RST) a TCP connection on common ports."""
    for port in ports:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout_sec)
        try:
            rc = sock.connect_ex((ip, port))
            if rc == 0 or rc == errno.ECONNREFUSED:
                return True
        except OSError:
            pass
        finally:
            sock.close()
    return False


def is_arp_reachable(ip: str) -> bool:
    """Return True if the kernel ARP entry for `ip` is actively REACHABLE."""
    try:
        out = subprocess.check_output(
            ["ip", "-4", "neigh", "show", ip],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=1.0,
        )
        return "REACHABLE" in out.split()
    except Exception:
        return False


def is_host_online(ip: str) -> bool:
    """Check if a LAN host is online via ICMP ping, TCP probe fallback, or active ARP REACHABLE."""
    ip = ip.strip()
    if not ip:
        return False
    if ping_host(ip, timeout_sec=1):
        return True
    if tcp_probe_host(ip):
        return True
    return is_arp_reachable(ip)


def read_arp_neighbors() -> Dict[str, str]:
    """Return mapping of ip -> normalized MAC from `ip neigh`."""
    neighbors: Dict[str, str] = {}
    try:
        out = subprocess.check_output(
            ["ip", "-4", "neigh", "show"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return neighbors

    for line in out.splitlines():
        parts = line.split()
        if "lladdr" not in parts:
            continue
        ip = parts[0]
        ll_idx = parts.index("lladdr")
        if ll_idx + 1 >= len(parts):
            continue
        raw_mac = parts[ll_idx + 1]
        if raw_mac == "00:00:00:00:00:00":
            continue
        try:
            neighbors[ip] = normalize_mac(raw_mac)
        except ValueError:
            continue
    return neighbors


def resolve_hostname(ip: str) -> str:
    try:
        host, _, _ = socket.gethostbyaddr(ip)
        return host.split(".")[0]
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Device Persistence
# ---------------------------------------------------------------------------

def load_devices() -> List[Dict[str, object]]:
    if not CONFIG_FILE.exists():
        return []
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get("devices"), list):
            return data["devices"]
    except Exception:
        pass
    return []


def save_devices(devices: List[Dict[str, object]]) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"devices": devices}
    tmp = CONFIG_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(CONFIG_FILE)


def load_app_icon() -> QIcon:
    for path in ICON_CANDIDATES:
        if path.exists():
            icon = QIcon(str(path))
            if not icon.isNull():
                return icon
    return QIcon.fromTheme("network-wired")


# ---------------------------------------------------------------------------
# Background Workers
# ---------------------------------------------------------------------------

class StatusCheckWorker(QObject):
    finished = pyqtSignal(dict)

    def __init__(self, ips: List[str]):
        super().__init__()
        self.ips = [ip for ip in ips if ip]

    def run(self) -> None:
        results: Dict[str, bool] = {}
        if self.ips:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, len(self.ips))) as pool:
                future_map = {pool.submit(is_host_online, ip): ip for ip in self.ips}
                for fut in concurrent.futures.as_completed(future_map):
                    ip = future_map[fut]
                    try:
                        results[ip] = fut.result()
                    except Exception:
                        results[ip] = False
        self.finished.emit(results)


class LanScanWorker(QObject):
    progress = pyqtSignal(str)
    finished = pyqtSignal(list)

    def run(self) -> None:
        ifaces = detect_lan_interfaces()
        all_hosts: List[str] = []
        own_ips = set()
        for info in ifaces:
            own_ips.add(info["ip"])
            net = ipaddress.IPv4Network(info["network"], strict=False)
            # Limit sweep to /24 (254 hosts) to stay fast
            if net.prefixlen < 24:
                net = ipaddress.IPv4Network(f"{info['ip']}/24", strict=False)
            for host in net.hosts():
                ip_str = str(host)
                if ip_str not in own_ips:
                    all_hosts.append(ip_str)

        if all_hosts:
            self.progress.emit(f"Scanning {len(all_hosts)} LAN addresses...")
            with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
                list(pool.map(lambda ip: ping_host(ip, 1), all_hosts))

        self.progress.emit("Reading ARP table & resolving hostnames...")
        neighbors = read_arp_neighbors()

        discovered: List[Dict[str, str]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            items = sorted(
                neighbors.items(),
                key=lambda kv: ipaddress.IPv4Address(kv[0]),
            )
            names = list(pool.map(lambda kv: resolve_hostname(kv[0]), items))
            for (ip, mac), hostname in zip(items, names):
                discovered.append(
                    {
                        "name": hostname or f"Device {ip.split('.')[-1]}",
                        "ip": ip,
                        "mac": mac,
                    }
                )
        self.finished.emit(discovered)


# ---------------------------------------------------------------------------
# Dialogs
# ---------------------------------------------------------------------------

class DeviceDialog(QDialog):
    def __init__(self, parent: Optional[QWidget] = None, device: Optional[Dict[str, object]] = None):
        super().__init__(parent)
        self.setWindowTitle("Edit Device" if device else "Add Device")
        self.setMinimumWidth(380)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("e.g., Gaming PC, Office Desktop")

        self.mac_edit = QLineEdit()
        self.mac_edit.setPlaceholderText("e.g., AA:BB:CC:DD:EE:FF")

        self.ip_edit = QLineEdit()
        self.ip_edit.setPlaceholderText("Optional (for online status check), e.g., 192.168.22.50")

        self.broadcast_edit = QLineEdit()
        self.broadcast_edit.setPlaceholderText(f"Auto ({default_broadcast_ip()})")

        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(9)

        if device:
            self.name_edit.setText(str(device.get("name", "")))
            self.mac_edit.setText(str(device.get("mac", "")))
            self.ip_edit.setText(str(device.get("ip", "")))
            self.broadcast_edit.setText(str(device.get("broadcast", "")))
            self.port_spin.setValue(int(device.get("port", 9) or 9))

        form.addRow("Device Name*:", self.name_edit)
        form.addRow("MAC Address*:", self.mac_edit)
        form.addRow("IP Address:", self.ip_edit)
        form.addRow("Broadcast IP:", self.broadcast_edit)
        form.addRow("UDP Port:", self.port_spin)
        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _on_accept(self) -> None:
        name = self.name_edit.text().strip()
        if not name:
            QMessageBox.warning(self, APP_NAME, "Please enter a device name.")
            self.name_edit.setFocus()
            return
        try:
            norm_mac = normalize_mac(self.mac_edit.text())
        except ValueError:
            QMessageBox.warning(
                self,
                APP_NAME,
                "Please enter a valid MAC address (e.g., AA:BB:CC:DD:EE:FF).",
            )
            self.mac_edit.setFocus()
            return

        ip_val = self.ip_edit.text().strip()
        if ip_val:
            try:
                ipaddress.IPv4Address(ip_val)
            except ValueError:
                QMessageBox.warning(self, APP_NAME, "IP Address must be a valid IPv4 address (or blank).")
                self.ip_edit.setFocus()
                return

        brd_val = self.broadcast_edit.text().strip()
        if brd_val:
            try:
                ipaddress.IPv4Address(brd_val)
            except ValueError:
                QMessageBox.warning(self, APP_NAME, "Broadcast IP must be a valid IPv4 address (or blank).")
                self.broadcast_edit.setFocus()
                return

        self.result_device = {
            "name": name,
            "mac": norm_mac,
            "ip": ip_val,
            "broadcast": brd_val,
            "port": int(self.port_spin.value()),
        }
        self.accept()


class LanScanDialog(QDialog):
    def __init__(self, parent: Optional[QWidget] = None, existing_macs: Optional[set] = None):
        super().__init__(parent)
        self.setWindowTitle("Scan Local Network")
        self.resize(560, 380)
        self.existing_macs = existing_macs or set()
        self.discovered: List[Dict[str, str]] = []
        self.selected_devices: List[Dict[str, object]] = []

        layout = QVBoxLayout(self)
        self.info_label = QLabel("Starting network scan...")
        layout.addWidget(self.info_label)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Hostname", "IP Address", "MAC Address"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.MultiSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        layout.addWidget(self.table)

        btn_row = QHBoxLayout()
        self.rescan_btn = QPushButton("Rescan")
        self.rescan_btn.clicked.connect(self.start_scan)
        btn_row.addWidget(self.rescan_btn)
        btn_row.addStretch()

        self.add_btn = QPushButton("Add Selected")
        self.add_btn.setEnabled(False)
        self.add_btn.clicked.connect(self._on_add)
        btn_row.addWidget(self.add_btn)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.reject)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)

        self.table.itemSelectionChanged.connect(
            lambda: self.add_btn.setEnabled(len(self.table.selectionModel().selectedRows()) > 0)
        )

        self._thread: Optional[QThread] = None
        self._worker: Optional[LanScanWorker] = None
        self.start_scan()

    def start_scan(self) -> None:
        self.rescan_btn.setEnabled(False)
        self.add_btn.setEnabled(False)
        self.table.setRowCount(0)
        self.info_label.setText("Scanning LAN devices (this takes ~2-3 seconds)...")

        self._thread = QThread(self)
        self._worker = LanScanWorker()
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self.info_label.setText)
        self._worker.finished.connect(self._on_scan_done)
        self._worker.finished.connect(self._thread.quit)
        self._thread.start()

    def _on_scan_done(self, discovered: List[Dict[str, str]]) -> None:
        self.discovered = discovered
        self.rescan_btn.setEnabled(True)
        self.table.setRowCount(len(discovered))
        for row, item in enumerate(discovered):
            name = item["name"]
            if item["mac"] in self.existing_macs:
                name += " (already saved)"
            self.table.setItem(row, 0, QTableWidgetItem(name))
            self.table.setItem(row, 1, QTableWidgetItem(item["ip"]))
            self.table.setItem(row, 2, QTableWidgetItem(item["mac"]))
        self.info_label.setText(
            f"Found {len(discovered)} device(s) on the LAN. Select any to add to Pi-WOL."
        )

    def _on_add(self) -> None:
        selected_rows = sorted(idx.row() for idx in self.table.selectionModel().selectedRows())
        self.selected_devices = []
        for row in selected_rows:
            item = self.discovered[row]
            self.selected_devices.append(
                {
                    "name": item["name"],
                    "mac": item["mac"],
                    "ip": item["ip"],
                    "broadcast": "",
                    "port": 9,
                }
            )
        self.accept()


# ---------------------------------------------------------------------------
# Main Window + System Tray Controller
# ---------------------------------------------------------------------------

class PiWolWindow(QMainWindow):
    def __init__(self, app: QApplication, start_hidden: bool = False):
        super().__init__()
        self.app = app
        self.icon = load_app_icon()
        self.setWindowTitle("Pi-WOL — Wake on LAN")
        self.setWindowIcon(self.icon)
        self.resize(700, 420)

        self.devices: List[Dict[str, object]] = load_devices()
        self.online_status: Dict[str, Optional[bool]] = {}
        self._status_thread: Optional[QThread] = None
        self._status_worker: Optional[StatusCheckWorker] = None
        self._quitting = False
        self._wake_poll_remaining = 0

        self._build_ui()
        self._build_tray()
        self._setup_ipc()

        # Periodic status refresh while window is open, plus faster polling right after Wake
        self._auto_refresh_timer = QTimer(self)
        self._auto_refresh_timer.setInterval(20000)
        self._auto_refresh_timer.timeout.connect(self._on_auto_refresh)
        self._auto_refresh_timer.start()

        self._wake_poll_timer = QTimer(self)
        self._wake_poll_timer.setInterval(5000)
        self._wake_poll_timer.timeout.connect(self._on_wake_poll)

        self.refresh_table()
        self.rebuild_tray_menu()

        if not start_hidden:
            self.show_and_raise()
            self.refresh_online_status()

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(12, 12, 12, 8)
        root.setSpacing(8)

        # Header + action bar
        top_bar = QHBoxLayout()
        add_btn = QPushButton("+ Add Device")
        add_btn.clicked.connect(self.add_device)

        scan_btn = QPushButton("Scan LAN")
        scan_btn.clicked.connect(self.scan_lan)

        self.edit_btn = QPushButton("Edit")
        self.edit_btn.setEnabled(False)
        self.edit_btn.clicked.connect(self.edit_selected)

        self.delete_btn = QPushButton("Delete")
        self.delete_btn.setEnabled(False)
        self.delete_btn.clicked.connect(self.delete_selected)

        self.wake_all_btn = QPushButton("Wake All")
        self.wake_all_btn.clicked.connect(self.wake_all_devices)

        self.refresh_btn = QPushButton("Check Status")
        self.refresh_btn.clicked.connect(self.refresh_online_status)

        for btn in (add_btn, scan_btn, self.edit_btn, self.delete_btn):
            top_bar.addWidget(btn)
        top_bar.addStretch()
        top_bar.addWidget(self.refresh_btn)
        top_bar.addWidget(self.wake_all_btn)
        root.addLayout(top_bar)

        # Device table
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Device", "MAC Address", "IP Address", "Status", "Action"])
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.Fixed)
        self.table.setColumnWidth(4, 96)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        self.table.cellDoubleClicked.connect(lambda row, _col: self.wake_device(row))
        root.addWidget(self.table)

        # Empty-state hint
        self.hint_label = QLabel(
            "Tip: Click '+ Add Device' or 'Scan LAN' to add machines. "
            "You can also click the Pi-WOL icon in the top toolbar anytime to wake devices in one click."
        )
        self.hint_label.setWordWrap(True)
        self.hint_label.setStyleSheet("color: #555; font-size: 11px;")
        root.addWidget(self.hint_label)

        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage(f"Ready — Broadcast: {default_broadcast_ip()}")

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(self.icon, self)
        self.tray.setToolTip("Pi-WOL — Click to Wake Devices on LAN")
        self.tray_menu = QMenu()
        self.tray.setContextMenu(self.tray_menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _setup_ipc(self) -> None:
        QLocalServer.removeServer(IPC_SERVER_NAME)
        self.ipc_server = QLocalServer(self)
        self.ipc_server.listen(IPC_SERVER_NAME)
        self.ipc_server.newConnection.connect(self._on_ipc_connection)

    def _on_ipc_connection(self) -> None:
        sock = self.ipc_server.nextPendingConnection()
        if not sock:
            return
        sock.waitForReadyRead(300)
        msg = bytes(sock.readAll()).decode("utf-8", errors="ignore").strip()
        sock.disconnectFromServer()
        if msg == "SHOW":
            self.show_and_raise()
            self.refresh_online_status()
        elif msg == "QUIT":
            self.quit_app()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.Trigger:
            # Left-click: pop up quick-wake menu right at cursor for 1-click wake
            self.rebuild_tray_menu()
            self.tray_menu.popup(QCursor.pos())
        elif reason == QSystemTrayIcon.DoubleClick:
            self.show_and_raise()
            self.refresh_online_status()

    def rebuild_tray_menu(self) -> None:
        self.tray_menu.clear()

        title_action = QAction("Wake on LAN", self.tray_menu)
        title_font = QFont()
        title_font.setBold(True)
        title_action.setFont(title_font)
        title_action.setEnabled(False)
        self.tray_menu.addAction(title_action)
        self.tray_menu.addSeparator()

        if not self.devices:
            empty_act = QAction("(No devices yet — click Manage)", self.tray_menu)
            empty_act.setEnabled(False)
            self.tray_menu.addAction(empty_act)
        else:
            for idx, dev in enumerate(self.devices):
                name = str(dev.get("name", "Unnamed"))
                mac = str(dev.get("mac", ""))
                act = QAction(f"⚡ Wake {name}  ({mac})", self.tray_menu)
                act.triggered.connect(lambda _checked=False, i=idx: self.wake_device(i, from_tray=True))
                self.tray_menu.addAction(act)

            if len(self.devices) > 1:
                self.tray_menu.addSeparator()
                wake_all = QAction("⚡ Wake All Devices", self.tray_menu)
                wake_all.triggered.connect(lambda: self.wake_all_devices(from_tray=True))
                self.tray_menu.addAction(wake_all)

        self.tray_menu.addSeparator()
        manage_act = QAction("Manage Devices / Scan LAN...", self.tray_menu)
        manage_act.triggered.connect(self._open_manager_from_tray)
        self.tray_menu.addAction(manage_act)

        quit_act = QAction("Quit Pi-WOL", self.tray_menu)
        quit_act.triggered.connect(self.quit_app)
        self.tray_menu.addAction(quit_act)

    def _open_manager_from_tray(self) -> None:
        self.show_and_raise()
        self.refresh_online_status()

    def show_and_raise(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _on_selection_changed(self) -> None:
        has_sel = len(self.table.selectionModel().selectedRows()) > 0
        self.edit_btn.setEnabled(has_sel)
        self.delete_btn.setEnabled(has_sel)

    def refresh_table(self) -> None:
        self.table.setRowCount(len(self.devices))
        self.wake_all_btn.setEnabled(len(self.devices) > 0)

        for row, dev in enumerate(self.devices):
            name = str(dev.get("name", ""))
            mac = str(dev.get("mac", ""))
            ip = str(dev.get("ip", ""))

            self.table.setItem(row, 0, QTableWidgetItem(name))
            self.table.setItem(row, 1, QTableWidgetItem(mac))
            self.table.setItem(row, 2, QTableWidgetItem(ip or "—"))

            status_item = QTableWidgetItem()
            status_item.setTextAlignment(Qt.AlignCenter)
            if not ip:
                status_item.setText("—")
                status_item.setForeground(QColor("#888888"))
            elif ip not in self.online_status:
                status_item.setText("Checking...")
                status_item.setForeground(QColor("#666666"))
            elif self.online_status[ip]:
                status_item.setText("Online")
                status_item.setForeground(QColor("#15803D"))
            else:
                status_item.setText("Offline")
                status_item.setForeground(QColor("#B91C1C"))
            self.table.setItem(row, 3, status_item)

            wake_btn = QPushButton("⚡ Wake")
            wake_btn.setStyleSheet(
                "QPushButton { background-color: #2563EB; color: white; font-weight: bold; "
                "border-radius: 4px; padding: 3px 10px; } "
                "QPushButton:hover { background-color: #1D4ED8; }"
            )
            wake_btn.clicked.connect(lambda _checked=False, r=row: self.wake_device(r))
            self.table.setCellWidget(row, 4, wake_btn)

        self._on_selection_changed()

    def _on_auto_refresh(self) -> None:
        if self.isVisible():
            self.refresh_online_status()

    def _start_wake_polling(self, ticks: int = 12) -> None:
        self._wake_poll_remaining = max(self._wake_poll_remaining, ticks)
        if not self._wake_poll_timer.isActive():
            self._wake_poll_timer.start()

    def _on_wake_poll(self) -> None:
        if self._wake_poll_remaining <= 0:
            self._wake_poll_timer.stop()
            return
        self._wake_poll_remaining -= 1
        self.refresh_online_status()

    def refresh_online_status(self) -> None:
        ips = [str(d.get("ip", "")).strip() for d in self.devices if str(d.get("ip", "")).strip()]
        if not ips:
            return
        if self._status_thread and self._status_thread.isRunning():
            return

        self.refresh_btn.setEnabled(False)
        self.status_bar.showMessage("Checking device online status...")

        thread = QThread(self)
        worker = StatusCheckWorker(ips)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(self._on_status_checked)
        worker.finished.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(lambda: self._clear_status_thread(thread))
        self._status_thread = thread
        self._status_worker = worker
        thread.start()

    def _clear_status_thread(self, finished_thread: QThread) -> None:
        if self._status_thread is finished_thread:
            self._status_thread = None
            self._status_worker = None

    def _on_status_checked(self, results: Dict[str, bool]) -> None:
        self.online_status.update(results)
        self.refresh_btn.setEnabled(True)
        self.refresh_table()
        online_count = sum(1 for v in results.values() if v)
        self.status_bar.showMessage(f"Status updated: {online_count}/{len(results)} online", 5000)

    def add_device(self) -> None:
        dlg = DeviceDialog(self)
        if dlg.exec_() == QDialog.Accepted:
            self.devices.append(dlg.result_device)
            save_devices(self.devices)
            self.refresh_table()
            self.rebuild_tray_menu()
            self.refresh_online_status()
            self.status_bar.showMessage(f"Added {dlg.result_device['name']}", 4000)

    def edit_selected(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        row = rows[0].row()
        dlg = DeviceDialog(self, device=self.devices[row])
        if dlg.exec_() == QDialog.Accepted:
            self.devices[row] = dlg.result_device
            save_devices(self.devices)
            self.refresh_table()
            self.rebuild_tray_menu()
            self.refresh_online_status()
            self.status_bar.showMessage(f"Updated {dlg.result_device['name']}", 4000)

    def delete_selected(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        row = rows[0].row()
        name = str(self.devices[row].get("name", "this device"))
        reply = QMessageBox.question(
            self,
            APP_NAME,
            f"Remove '{name}' from Pi-WOL?",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply == QMessageBox.Yes:
            self.devices.pop(row)
            save_devices(self.devices)
            self.refresh_table()
            self.rebuild_tray_menu()
            self.status_bar.showMessage(f"Removed {name}", 4000)

    def scan_lan(self) -> None:
        existing_macs = {str(d.get("mac", "")).upper() for d in self.devices}
        dlg = LanScanDialog(self, existing_macs=existing_macs)
        if dlg.exec_() == QDialog.Accepted and dlg.selected_devices:
            added = 0
            for dev in dlg.selected_devices:
                if str(dev["mac"]).upper() not in existing_macs:
                    self.devices.append(dev)
                    existing_macs.add(str(dev["mac"]).upper())
                    added += 1
            if added:
                save_devices(self.devices)
                self.refresh_table()
                self.rebuild_tray_menu()
                self.refresh_online_status()
                self.status_bar.showMessage(f"Added {added} device(s) from LAN scan", 5000)

    def wake_device(self, index: int, from_tray: bool = False) -> None:
        if index < 0 or index >= len(self.devices):
            return
        dev = self.devices[index]
        name = str(dev.get("name", "Device"))
        mac = str(dev.get("mac", ""))
        brd = str(dev.get("broadcast", ""))
        port = int(dev.get("port", 9) or 9)
        try:
            targets = send_wol_packet(mac, broadcast=brd, port=port)
            msg = f"Sent Wake-on-LAN packet to {name} ({mac}) via {', '.join(targets)}"
            self.status_bar.showMessage(msg, 6000)
            self._start_wake_polling()
            if from_tray or not self.isVisible():
                self.tray.showMessage(APP_NAME, f"Waking {name} ({mac})", self.icon, 3000)
        except Exception as exc:
            err = f"Failed to wake {name}: {exc}"
            self.status_bar.showMessage(err, 6000)
            if from_tray or not self.isVisible():
                self.tray.showMessage(APP_NAME, err, QSystemTrayIcon.Warning, 4000)
            else:
                QMessageBox.critical(self, APP_NAME, err)

    def wake_all_devices(self, from_tray: bool = False) -> None:
        if not self.devices:
            return
        ok = 0
        errors: List[str] = []
        for dev in self.devices:
            try:
                send_wol_packet(
                    str(dev.get("mac", "")),
                    broadcast=str(dev.get("broadcast", "")),
                    port=int(dev.get("port", 9) or 9),
                )
                ok += 1
            except Exception as exc:
                errors.append(f"{dev.get('name')}: {exc}")
        summary = f"Sent Wake-on-LAN packets to {ok}/{len(self.devices)} device(s)."
        if errors:
            summary += " Errors: " + "; ".join(errors)
        self.status_bar.showMessage(summary, 6000)
        self._start_wake_polling()
        if from_tray or not self.isVisible():
            self.tray.showMessage(APP_NAME, summary, self.icon, 3500)

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._quitting or not self.tray.isVisible():
            event.accept()
        else:
            event.ignore()
            self.hide()

    def quit_app(self) -> None:
        self._quitting = True
        self.tray.hide()
        self.ipc_server.close()
        self.app.quit()


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------

def notify_existing_instance(command: str = "SHOW") -> bool:
    sock = QLocalSocket()
    sock.connectToServer(IPC_SERVER_NAME)
    if sock.waitForConnected(250):
        sock.write(command.encode("utf-8"))
        sock.flush()
        sock.waitForBytesWritten(250)
        sock.disconnectFromServer()
        return True
    return False


def cli_wake(target: str, broadcast: str = "", port: int = 9) -> int:
    devices = load_devices()
    # Try matching by saved device name (case-insensitive)
    for dev in devices:
        if str(dev.get("name", "")).lower() == target.lower():
            targets = send_wol_packet(
                str(dev["mac"]),
                broadcast=broadcast or str(dev.get("broadcast", "")),
                port=port or int(dev.get("port", 9) or 9),
            )
            print(f"Sent WOL magic packet to {dev['name']} ({dev['mac']}) via {', '.join(targets)}")
            return 0
    # Otherwise treat target as raw MAC address
    norm_mac = normalize_mac(target)
    targets = send_wol_packet(norm_mac, broadcast=broadcast, port=port)
    print(f"Sent WOL magic packet to {norm_mac} via {', '.join(targets)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Pi-WOL: Wake-on-LAN toolbar tool for Raspberry Pi OS")
    parser.add_argument("--tray", action="store_true", help="Start minimized in the system tray")
    parser.add_argument("--wake", metavar="NAME_OR_MAC", help="Send a WOL packet from CLI and exit")
    parser.add_argument("--broadcast", default="", help="Override broadcast IP (CLI mode)")
    parser.add_argument("--port", type=int, default=9, help="UDP port (default: 9)")
    args = parser.parse_args()

    if args.wake:
        try:
            return cli_wake(args.wake, broadcast=args.broadcast, port=args.port)
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setQuitOnLastWindowClosed(False)

    # Single-instance check
    if notify_existing_instance("SHOW" if not args.tray else "PING"):
        return 0

    # Allow Ctrl+C in terminal to close cleanly
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    sig_timer = QTimer()
    sig_timer.start(300)
    sig_timer.timeout.connect(lambda: None)

    window = PiWolWindow(app, start_hidden=args.tray)
    # Keep reference alive
    app._pi_wol_window = window  # type: ignore[attr-defined]
    return app.exec_()


if __name__ == "__main__":
    sys.exit(main())
