#!/bin/bash

# Exit immediately on error
set -e

# Get current working directory
APP_DIR=$(pwd)
SERVICE_NAME="forward-bot"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
CURRENT_USER=$(whoami)

echo "====================================="
echo "  🚀 Installing TG-Sync-AutoForward-SaveRestricted-Bot (Debian)"
echo "====================================="

# Ensure script is run as root/sudo (writing to /etc/systemd/ requires privileges)
if [ "$EUID" -ne 0 ]; then
  echo "❌ Please run this script as root (e.g. sudo bash install.sh)"
  exit 1
fi

# Check if config.yaml exists
if [ ! -f "${APP_DIR}/config.yaml" ]; then
    echo "⚠️ Warning: config.yaml not found!"
    echo "Please copy config.example.yaml to config.yaml and fill in your credentials before starting."
fi

echo "📦 Creating Python virtual environment (venv)..."
if ! command -v python3 &> /dev/null; then
    echo "❌ python3 not found. Please run: apt update && apt install python3 python3-venv python3-pip"
    exit 1
fi

if [ ! -d "venv" ]; then
    python3 -m venv venv
else
    echo "✅ Existing venv found, skipping creation..."
fi
# Activate environment
source venv/bin/activate

echo "⬇️ Installing dependencies..."
pip install --upgrade pip
if [ -f "requirements.txt" ]; then
    pip install --upgrade -r requirements.txt
else
    echo "⚠️ requirements.txt not found, skipping dependency installation."
fi

echo "🔍 Checking acceleration module (cryptg)..."
if python3 -c "import cryptg" &> /dev/null; then
    echo "✅ cryptg acceleration module loaded (C/Rust AES)"
else
    echo "⚠️ cryptg not found; falling back to slower pure-python pyaes. If install failed, ensure build-essential and python3-dev are installed."
fi

echo "⚙️ Generating systemd service file: ${SERVICE_FILE}"
cat > "${SERVICE_FILE}" << EOF
[Unit]
Description=Telegram Forwarder Bot service
After=network.target

[Service]
Type=simple
User=${CURRENT_USER}
WorkingDirectory=${APP_DIR}
ExecStart=${APP_DIR}/venv/bin/python ${APP_DIR}/main.py
Restart=on-failure
RestartSec=30
StartLimitIntervalSec=600
StartLimitBurst=10

[Install]
WantedBy=multi-user.target
EOF

echo "🔄 Reloading systemd configuration..."
systemctl daemon-reload

echo "✅ Enabling service on boot..."
systemctl enable ${SERVICE_NAME}.service

echo "▶️ Starting service..."
systemctl restart ${SERVICE_NAME}.service

echo "====================================="
echo "🎉 Installation complete and service started!"
echo "====================================="
echo "Useful systemd commands:"
echo "Check status   : systemctl status ${SERVICE_NAME}"
echo "Follow logs    : journalctl -u ${SERVICE_NAME} -f"
echo "Stop service   : systemctl stop ${SERVICE_NAME}"
echo "Restart service: systemctl restart ${SERVICE_NAME}"
echo "Disable service: systemctl disable ${SERVICE_NAME}"
