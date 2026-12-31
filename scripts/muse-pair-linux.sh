#!/usr/bin/env bash
# WatchBot <-> Meta Muse One-Time BLE Pairing Helper (Raspberry Pi / Linux with BlueZ)
#
# Recommended usage (avoids leaving your SDK token in shell history / ps):
#   bash scripts/muse-pair-linux.sh
#   MUSE_SDK_TOKEN="mgst_xxxxxxxx" bash scripts/muse-pair-linux.sh
#   bash scripts/muse-pair-linux.sh --export-only   # Export existing pairing on this Pi
#
# Options:
#   --output, -o <path>   Output bundle path (default: ./muse_pairing_bundle.json)
#   --export-only         Skip BLE pairing and export from /var/lib/musegadget
#   --keep-state          Keep /var/lib/musegadget credentials on this Pi (NOT recommended)
#   --uninstall           Also uninstall /opt/musegadget and musegadget.service after export
#   --sdk-token <tok>     (Legacy) Pass SDK token via CLI (prefer MUSE_SDK_TOKEN env or prompt)
#
# What it does:
#   1. Writes SDK token to /var/lib/musegadget/sdk_token via stdin (dir 700, file 600)
#      so the token never appears in ps arguments.
#   2. Runs the pinned official facebookincubator/muse-gadget-sdk installer (--from pinned commit)
#      to complete one-time BLE pairing.
#   3. Stops & disables the Pi's background `musegadget` service so it does NOT compete
#      with WatchBot Gateway for the same Muse session.
#   4. Bundles pairing.json + identity.json + sdk_token into ./muse_pairing_bundle.json
#      with chmod 600 for one-click upload in WatchBot Web Console.
#   5. Deletes credentials in /var/lib/musegadget on this Pi (unless --keep-state) so
#      no command-executing official gadget credentials remain behind.

set -euo pipefail

SDK_TOKEN="${MUSE_SDK_TOKEN:-}"
OUTPUT_PATH="${PWD}/muse_pairing_bundle.json"
EXPORT_ONLY=0
KEEP_STATE=0
UNINSTALL_GADGET=0
STATE_DIR="/var/lib/musegadget"
# Pin both install.sh and installed Python package to verified full commit (override via MUSE_SDK_COMMIT if needed)
MUSE_SDK_COMMIT="${MUSE_SDK_COMMIT:-5e011153dca517d7f75ac530ab868f083f38880d}"
MUSE_SDK_SOURCE="git+https://github.com/facebookincubator/muse-gadget-sdk@${MUSE_SDK_COMMIT}#subdirectory=linux"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --sdk-token)
      SDK_TOKEN="${2:-}"
      echo "⚠️  Warning: --sdk-token leaves the token in your shell history and in ps. Use the MUSE_SDK_TOKEN environment variable or the prompt instead." >&2
      shift 2
      ;;
    --output|-o)
      OUTPUT_PATH="${2:-}"
      shift 2
      ;;
    --export-only)
      EXPORT_ONLY=1
      shift
      ;;
    --keep-state)
      KEEP_STATE=1
      shift
      ;;
    --uninstall)
      UNINSTALL_GADGET=1
      shift
      ;;
    --help|-h)
      sed -n '2,26p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

if [[ "$EXPORT_ONLY" -eq 0 ]]; then
  if [[ -z "$SDK_TOKEN" ]]; then
    echo "Get an SDK token (mgst_...) at https://gadgets.muse.ai/settings/sdk-tokens"
    read -r -s -p "Paste your SDK token (it will not be shown): " SDK_TOKEN
    echo ""
  fi
  if [[ -z "$SDK_TOKEN" ]]; then
    echo "❌ No SDK token. Stopped." >&2
    exit 1
  fi

  # Write SDK token via shell builtin stdin before installing/pairing (dir 700, file 600)
  # so the token NEVER appears in `ps` command-line arguments even on first install!
  echo "🔑 Saving the SDK token to ${STATE_DIR}/sdk_token (only root can read it)..."
  sudo install -d -m 700 "$STATE_DIR"
  printf '%s\n' "$SDK_TOKEN" | sudo tee "${STATE_DIR}/sdk_token" >/dev/null
  sudo chmod 600 "${STATE_DIR}/sdk_token"

  if ! command -v musegadget >/dev/null 2>&1 && [[ ! -x /opt/musegadget/venv/bin/musegadget ]]; then
    echo "📦 Installing the official muse-gadget-sdk @ ${MUSE_SDK_COMMIT:0:7}, used only for this pairing..."
    TMP_INSTALL="$(mktemp /tmp/musegadget-install-XXXXXX.sh)"
    trap 'rm -f "$TMP_INSTALL"' EXIT
    curl -fsSL "https://raw.githubusercontent.com/facebookincubator/muse-gadget-sdk/${MUSE_SDK_COMMIT}/linux/install.sh" -o "$TMP_INSTALL"
    # Install pinned commit (not @main) and reuse pre-written ${STATE_DIR}/sdk_token without --sdk-token argv
    bash "$TMP_INSTALL" --from "$MUSE_SDK_SOURCE"
  else
    MUSE_BIN="$(command -v musegadget || echo /opt/musegadget/venv/bin/musegadget)"
    echo ""
    echo "📱 In the Muse app on your phone:"
    echo "   1. Settings > Devices > Developer mode > turn on Allow community devices"
    echo "   2. Settings > Devices > Add Device (+) > choose the MuseGadgetXXXXXX shown below"
    echo "   3. In the Wi-Fi step, choose the network that is already connected"
    echo ""
    sudo "$MUSE_BIN" pair --force
  fi
fi

# Always stop & disable Pi background daemon so WatchBot Gateway exclusively owns the session
if command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files | grep -q '^musegadget\.service'; then
  echo "🛑 Turning off the musegadget service on this device, so only the WatchBot Gateway connects to Muse..."
  sudo systemctl disable --now musegadget.service || true
fi

echo "📦 Exporting the pairing file -> ${OUTPUT_PATH}"
# Pass SDK token via environment variable rather than argv so it is never visible in ps
MUSE_SDK_TOKEN="$SDK_TOKEN" sudo --preserve-env=MUSE_SDK_TOKEN python3 - "$STATE_DIR" "$OUTPUT_PATH" "$(id -u)" "$(id -g)" <<'PYEOF'
import json, os, pathlib, sys

state_dir = pathlib.Path(sys.argv[1])
out_path = pathlib.Path(sys.argv[2])
uid, gid = int(sys.argv[3]), int(sys.argv[4])
env_sdk_token = os.environ.get("MUSE_SDK_TOKEN", "").strip()

pairing_file = state_dir / "pairing.json"
identity_file = state_dir / "identity.json"
sdk_token_file = state_dir / "sdk_token"

if not pairing_file.exists():
    raise SystemExit(f"❌ {pairing_file} was not found. Check that the Bluetooth pairing finished.")

pairing = json.loads(pairing_file.read_text(encoding="utf-8"))
identity = json.loads(identity_file.read_text(encoding="utf-8")) if identity_file.exists() else {}
sdk_token = env_sdk_token
if not sdk_token and sdk_token_file.exists():
    sdk_token = sdk_token_file.read_text(encoding="utf-8").strip()

bundle = {
    "format": "watchbot-muse-bundle-v1",
    "pairing": pairing,
    "identity": identity,
    "sdk_token": sdk_token,
}
out_path.write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
os.chmod(out_path, 0o600)
try:
    os.chown(out_path, uid, gid)
except OSError:
    pass
print(f"✅ Created {out_path} (permissions 600)")
PYEOF

if [[ "$KEEP_STATE" -eq 0 ]]; then
  echo "🧹 Deleting the pairing data on this device (${STATE_DIR}), so no second copy of the credentials is left..."
  sudo rm -f "${STATE_DIR}/pairing.json" "${STATE_DIR}/identity.json" "${STATE_DIR}/sdk_token"
  sudo rmdir "$STATE_DIR" 2>/dev/null || true
else
  echo "⚠️  Kept ${STATE_DIR} because of --keep-state. When you no longer need it, run: sudo rm -rf ${STATE_DIR}"
fi

if [[ "$UNINSTALL_GADGET" -eq 1 ]]; then
  echo "🗑️  Uninstalling the official musegadget package and its systemd service..."
  sudo rm -f /etc/systemd/system/musegadget.service /usr/local/bin/musegadget
  sudo rm -rf /opt/musegadget
  if command -v systemctl >/dev/null 2>&1; then
    sudo systemctl daemon-reload || true
  fi
fi

echo ""
echo "🎉 Next steps:"
echo "   1. Copy ${OUTPUT_PATH} to the computer where the WatchBot web console is open"
echo "   2. Go to Settings → Chat models → Add model → Meta Muse (beta). After you create it, select \"Import credentials\" and choose the file"
echo "   3. Once it is connected, delete ${OUTPUT_PATH} right away, both here and on the computer"
if [[ "$UNINSTALL_GADGET" -eq 0 ]]; then
  echo "   4. (Optional) To also remove the official musegadget program from this device, run:"
  echo "      sudo rm -rf /opt/musegadget /etc/systemd/system/musegadget.service /usr/local/bin/musegadget && sudo systemctl daemon-reload"
fi
