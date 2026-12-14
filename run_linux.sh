#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR"

VENV_DIR="$APP_DIR/.venv"
ICON_DIR="$HOME/.local/share/icons/hicolor/scalable/apps"
DESKTOP_FILE="$HOME/.local/share/applications/rajagiri-hub.desktop"

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 is required. Install with: sudo apt update && sudo apt install -y python3 python3-venv python3-pip"
  exit 1
fi

if [ ! -d "$VENV_DIR" ]; then
  echo "[Rajagiri Hub] Creating Python virtual environment in $VENV_DIR..."
  python3 -m venv --system-site-packages "$VENV_DIR"
fi

# Install dependencies if Flask or requests isn't installed yet
if ! "$VENV_DIR/bin/python" -c "import flask, requests" >/dev/null 2>&1; then
  echo "[Rajagiri Hub] Installing Python dependencies..."
  "$VENV_DIR/bin/pip" install --upgrade pip
  "$VENV_DIR/bin/pip" install -r "$APP_DIR/requirements.txt"
fi

if ! "$VENV_DIR/bin/python" -c "import gi; gi.require_version('WebKit2', '4.1')" >/dev/null 2>&1; then
  echo "[Rajagiri Hub] Tip: for an embedded desktop window instead of your browser, install:"
  echo "  sudo apt install -y python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-webkit2-4.1"
fi

# Optionally install Desktop entry for Ubuntu App Launcher (unless --no-desktop)
if [ "${1:-}" != "--no-desktop" ]; then
  mkdir -p "$(dirname "$DESKTOP_FILE")" "$ICON_DIR"
  cat > "$ICON_DIR/rajagiri-hub.svg" <<'EOF'
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">
  <rect width="128" height="128" rx="28" fill="#09090b"/>
  <rect x="6" y="6" width="116" height="116" rx="24" fill="none" stroke="#6366f1" stroke-opacity="0.45" stroke-width="3"/>
  <path d="M36 92V36h26c16 0 26 8 26 21 0 10-6 17-16 20l18 15H72L56 79h-6v13H36zm14-25h11c8 0 13-4 13-10s-5-10-13-10H50v20z" fill="#fafafa"/>
  <circle cx="96" cy="34" r="9" fill="#10b981"/>
</svg>
EOF
  cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Type=Application
Name=Rajagiri Hub
Comment=Rajagiri Campus Wi-Fi (nmcli), Fedena ERP, Moodle LMS & Mail
Exec="$VENV_DIR/bin/python" "$APP_DIR/app.py"
Icon=rajagiri-hub
Terminal=false
Categories=Education;Utility;
EOF
  chmod +x "$DESKTOP_FILE"
fi

echo "[Rajagiri Hub] Launching Compact Ubuntu Mode..."
exec "$VENV_DIR/bin/python" "$APP_DIR/app.py" "$@"
