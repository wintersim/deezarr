#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR="/opt/deezarr"
SERVICE_USER="deezarr"
SERVICE_GROUP="media"

echo "=== Deezarr Installer ==="

# Check root
if [[ $EUID -ne 0 ]]; then
    echo "Run as root (sudo ./install.sh)"
    exit 1
fi

# Create service user if it doesn't exist
if ! id "$SERVICE_USER" &>/dev/null; then
    echo "Creating user '$SERVICE_USER' in group '$SERVICE_GROUP'..."
    useradd -r -s /usr/sbin/nologin -g "$SERVICE_GROUP" -d "$INSTALL_DIR" "$SERVICE_USER"
else
    echo "User '$SERVICE_USER' already exists"
fi

# Create install directory
echo "Installing to $INSTALL_DIR..."
mkdir -p "$INSTALL_DIR/deezarr"

# Copy application files
cp pyproject.toml "$INSTALL_DIR/"
cp deezarr/__init__.py \
   deezarr/main.py \
   deezarr/config.py \
   deezarr/deezer_service.py \
   deezarr/indexer.py \
   deezarr/downloader.py \
   deezarr/queue.py \
   deezarr/nzb.py \
   "$INSTALL_DIR/deezarr/"

# Copy config if not already present
if [[ ! -f "$INSTALL_DIR/config.json" ]]; then
    if [[ -f config.json ]]; then
        cp config.json "$INSTALL_DIR/"
    else
        cp config.example.json "$INSTALL_DIR/config.json"
        echo "NOTE: Edit $INSTALL_DIR/config.json with your ARL token and download dir"
    fi
else
    echo "Keeping existing config.json"
fi

# Create venv and install
echo "Setting up Python environment..."
python3 -m venv "$INSTALL_DIR/.venv"
"$INSTALL_DIR/.venv/bin/pip" install -q -e "$INSTALL_DIR" 2>&1 | tail -3

# Create data dir for SQLite DB
DB_DIR="$(eval echo ~$SERVICE_USER)/.local/share/deezarr"
mkdir -p "$DB_DIR"

# Pre-create default download staging dir so systemd's ReadWritePaths doesn't
# fail at namespace setup time when the directory doesn't exist yet.
DEFAULT_DOWNLOAD_DIR="/var/tmp/deezarr"
mkdir -p "$DEFAULT_DOWNLOAD_DIR"

# Fix ownership
chown -R "$SERVICE_USER:$SERVICE_GROUP" "$INSTALL_DIR"
chown -R "$SERVICE_USER:$SERVICE_GROUP" "$DB_DIR"
chown "$SERVICE_USER:$SERVICE_GROUP" "$DEFAULT_DOWNLOAD_DIR"
# Restrict config.json — it contains the ARL token
chmod 640 "$INSTALL_DIR/config.json"

# Install systemd service
echo "Installing systemd service..."
cp deezarr.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable deezarr

echo ""
echo "=== Done ==="
echo ""
echo "  Config:  $INSTALL_DIR/config.json"
echo "  Logs:    journalctl -u deezarr -f"
echo ""
echo "  Start:   sudo systemctl start deezarr"
echo "  Stop:    sudo systemctl stop deezarr"
echo "  Status:  sudo systemctl status deezarr"
