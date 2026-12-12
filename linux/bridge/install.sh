#!/usr/bin/env bash
# coach-mpris-bridge - "now playing" for the Linux builds of CoachNowPlaying and EtsNowPlaying (per user, no root).
#   ./linux/bridge/install.sh              install/refresh the bridge as a systemd user service (starts at login)
#   ./linux/bridge/install.sh --uninstall  stop and remove the service (the YAMNet model and venv are kept)
# NO_YAMNET=1 skips talk detection (onnxruntime + a 14 MB model in a private Python environment).
# The plugins' own installers call this; it is safe to run again (it restarts the service on the current files).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
NAME=coach-mpris-bridge
have() { command -v "$1" >/dev/null 2>&1; }

case "${1:-}" in
  --uninstall)
    systemctl --user disable --now "$NAME.service" 2>/dev/null || true
    rm -f "$UNIT_DIR/$NAME.service"; systemctl --user daemon-reload || true
    echo "Bridge removed."; exit 0 ;;
  -h|--help) sed -n '2,6p' "$0"; exit 0 ;;
  "") ;;
  *) echo "unknown option: $1" >&2; exit 2 ;;
esac

python3 -c "from gi.repository import Gio" 2>/dev/null || {
  echo "PyGObject is missing (Arch: python-gobject, Debian/Ubuntu: python3-gi, Fedora: python3-gobject)" >&2; exit 1; }

# Talk detection (optional): YAMNet speech/music model in a private Python environment.
DATA="${XDG_DATA_HOME:-$HOME/.local/share}/$NAME"
PY=python3
if [[ "${NO_YAMNET:-0}" != 1 ]]; then
  echo "==> talk detection: Python venv with onnxruntime + YAMNet (set NO_YAMNET=1 to skip)"
  if [[ ! -x "$DATA/venv/bin/python" ]]; then
    python3 -m venv --system-site-packages "$DATA/venv"
  fi
  if "$DATA/venv/bin/pip" install -q onnxruntime numpy >/dev/null 2>&1; then
    PY="$DATA/venv/bin/python"
    if [[ ! -f "$DATA/model/yamnet-onnx-float/yamnet.onnx" ]]; then
      mkdir -p "$DATA/model"
      # Pinned: the model is loaded by onnxruntime, so only unpack the exact release archive.
      YAMNET_SHA256=cf08212c3b9c03160d3c343a5cf99dd53edcb3176b49b6dd330d7d0480abd309
      curl -fsSL -o "$DATA/model/y.zip" \
        https://qaihub-public-assets.s3.us-west-2.amazonaws.com/qai-hub-models/models/yamnet/releases/v0.66.0/yamnet-onnx-float.zip \
        && echo "$YAMNET_SHA256  $DATA/model/y.zip" | sha256sum -c --status \
        && (cd "$DATA/model" && unzip -o -q y.zip && rm -f y.zip) \
        || { rm -f "$DATA/model/y.zip"; echo "    (model download failed or checksum mismatch - talk detection by name only)"; }
    fi
  else
    echo "    (pip install failed - talk detection by name and Shazam misses only)"
  fi
fi

mkdir -p "$UNIT_DIR"
chmod +x "$HERE/$NAME.py"
sed -e "s|@BRIDGE@|$HERE/$NAME.py|" -e "s|/usr/bin/env python3|$PY|" "$HERE/$NAME.service" > "$UNIT_DIR/$NAME.service"
systemctl --user daemon-reload
systemctl --user enable "$NAME.service" >/dev/null 2>&1; systemctl --user restart "$NAME.service"
echo "==> bridge service running from $HERE: systemctl --user status $NAME"

have songrec && have pw-record || echo "    tip: install songrec (and PipeWire's pw-record) to identify songs on stations that don't send them"
