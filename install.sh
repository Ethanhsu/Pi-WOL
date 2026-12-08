#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$HOME/.local/share/pi-wol"
BIN_DIR="$HOME/.local/bin"
APPS_DIR="$HOME/.local/share/applications"
ICON_SVG_DIR="$HOME/.local/share/icons/hicolor/scalable/apps"
ICON_PNG_DIR="$HOME/.local/share/icons/hicolor/64x64/apps"
AUTOSTART_DIR="$HOME/.config/autostart"
PANEL_FILE="$HOME/.config/lxpanel-pi/panels/panel"

mkdir -p "$APP_DIR" "$BIN_DIR" "$APPS_DIR" "$ICON_SVG_DIR" "$ICON_PNG_DIR" "$AUTOSTART_DIR"

SCRIPT_SRC="$(cd "$(dirname "$0")" && pwd)"
cp "$SCRIPT_SRC/pi_wol.py" "$APP_DIR/pi_wol.py"
chmod +x "$APP_DIR/pi_wol.py"

if [ -f "$SCRIPT_SRC/pi-wol.svg" ]; then
    cp "$SCRIPT_SRC/pi-wol.svg" "$APP_DIR/pi-wol.svg"
    cp "$SCRIPT_SRC/pi-wol.svg" "$ICON_SVG_DIR/pi-wol.svg"
fi

# Generate crisp 64x64 PNG icon using PyQt5 (works everywhere without QtSvg plugin)
QT_QPA_PLATFORM=offscreen python3 - <<'PYEOF'
import os
from pathlib import Path
from PyQt5.QtCore import Qt, QPointF, QRectF
from PyQt5.QtGui import QColor, QImage, QLinearGradient, QPainter, QPainterPath, QPen, QPolygonF
from PyQt5.QtWidgets import QApplication

app = QApplication([])
size = 64
img = QImage(size, size, QImage.Format_ARGB32_Premultiplied)
img.fill(Qt.transparent)

p = QPainter(img)
p.setRenderHint(QPainter.Antialiasing, True)

# Rounded blue gradient badge
grad = QLinearGradient(4, 4, 60, 60)
grad.setColorAt(0.0, QColor("#2563EB"))
grad.setColorAt(1.0, QColor("#0EA5E9"))
p.setPen(Qt.NoPen)
p.setBrush(grad)
p.drawRoundedRect(QRectF(4, 4, 56, 56), 14, 14)

# Power arc (open at top)
pen = QPen(QColor("#FFFFFF"), 5.2, Qt.SolidLine, Qt.RoundCap)
p.setPen(pen)
p.setBrush(Qt.NoBrush)
# Qt angles are in 1/16th of a degree, 0 = 3 o'clock, counter-clockwise
p.drawArc(QRectF(17.5, 19.5, 29, 29), 135 * 16, 270 * 16)

# Lightning bolt
bolt = QPolygonF([
    QPointF(34.5, 11.5),
    QPointF(26.0, 31.0),
    QPointF(32.5, 31.0),
    QPointF(29.0, 44.5),
    QPointF(39.0, 26.0),
    QPointF(32.5, 26.0),
])
p.setPen(QPen(QColor("#FFFFFF"), 1.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
p.setBrush(QColor("#FDE047"))
p.drawPolygon(bolt)
p.end()

home = Path.home()
for out_path in [
    home / ".local/share/pi-wol/pi-wol.png",
    home / ".local/share/icons/hicolor/64x64/apps/pi-wol.png",
]:
    img.save(str(out_path), "PNG")
print("Generated PNG icons successfully.")
PYEOF

# CLI launcher wrapper
cat > "$BIN_DIR/pi-wol" <<EOF
#!/usr/bin/env bash
exec python3 "$APP_DIR/pi_wol.py" "\$@"
EOF
chmod +x "$BIN_DIR/pi-wol"

# Desktop entry (for Application Menu & Toolbar Launchbar)
cat > "$APPS_DIR/pi-wol.desktop" <<EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=Pi-WOL
GenericName=Wake on LAN
Comment=Wake devices on your local network
Exec=$BIN_DIR/pi-wol
Icon=$APP_DIR/pi-wol.png
Terminal=false
Categories=Network;Utility;
StartupNotify=false
EOF

# Autostart entry (starts minimized in top-right system tray on login)
cat > "$AUTOSTART_DIR/pi-wol.desktop" <<EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=Pi-WOL Tray
Comment=Wake-on-LAN system tray applet
Exec=$BIN_DIR/pi-wol --tray
Icon=$APP_DIR/pi-wol.png
Terminal=false
Hidden=false
X-GNOME-Autostart-enabled=true
EOF

# Add Pi-WOL button to lxpanel-pi top-left launchbar (idempotent, with backup outside panels/)
if [ -f "$PANEL_FILE" ]; then
    if ! grep -q "id=pi-wol.desktop" "$PANEL_FILE"; then
        cp "$PANEL_FILE" "$HOME/.config/lxpanel-pi/panel.bak.$(date +%Y%m%d%H%M%S)"
        python3 - "$PANEL_FILE" <<'PYEOF'
import sys
from pathlib import Path

panel_path = Path(sys.argv[1])
text = panel_path.read_text(encoding="utf-8")

marker = "type=launchbar"
idx = text.find(marker)
if idx != -1:
    cfg_idx = text.find("Config {", idx)
    if cfg_idx != -1:
        depth = 0
        insert_pos = -1
        for i in range(cfg_idx, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    insert_pos = i
                    break
        if insert_pos != -1:
            # Strip trailing spaces right before closing '}' so indentation stays clean
            prefix = text[:insert_pos].rstrip(" ")
            button_block = "    Button {\n      id=pi-wol.desktop\n    }\n  "
            new_text = prefix + button_block + text[insert_pos:]
            panel_path.write_text(new_text, encoding="utf-8")
            print("Added pi-wol.desktop to lxpanel-pi launchbar.")
PYEOF
    else
        echo "pi-wol.desktop already present in lxpanel-pi launchbar."
    fi
fi

# Update desktop database if available
update-desktop-database "$APPS_DIR" 2>/dev/null || true

echo "Pi-WOL installation complete!"
