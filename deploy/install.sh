#!/usr/bin/env bash
# K.I.T.T. voicebox installer for Raspberry Pi OS Lite (64-bit, Bookworm or Trixie).
#
#   git clone -b v2 https://github.com/RetoHB/K.I.T.T..git && cd K.I.T.T. && ./deploy/install.sh
#
# Options:
#   --hostname NAME   set the hostname (web UI at http://NAME.local), e.g. --hostname kitt
#   --app-only        only (re)install the Python app, models, sounds and user service (no sudo);
#                     used by the headless updater
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA="${KITT_DATA_DIR:-$HOME/.local/share/kitt}"
CONF="${KITT_CONFIG_DIR:-$HOME/.config/kitt}"
APP_ONLY=0
NEW_HOSTNAME=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --app-only) APP_ONLY=1 ;;
    --hostname) NEW_HOSTNAME="$2"; shift ;;
    *) echo "unknown option $1"; exit 1 ;;
  esac
  shift
done

say() { printf '\n\033[1;31m▶\033[0m \033[1m%s\033[0m\n' "$*"; }
USER_NAME="$(id -un)"
[[ "$USER_NAME" == "root" ]] && { echo "Run as your normal user (not root/sudo)."; exit 1; }
[[ "$(uname -m)" != "aarch64" ]] && echo "WARNING: a 64-bit OS (aarch64) is strongly recommended."

# ---------------------------------------------------------------- system part
if [[ $APP_ONLY -eq 0 ]]; then
  say "Installing system packages"
  sudo apt-get update -q
  WANT="git python3-venv python3-dev libportaudio2 ffmpeg i2c-tools network-manager avahi-daemon
        pipewire pipewire-pulse pipewire-alsa wireplumber pulseaudio-utils libspa-0.2-modules
        unattended-upgrades iw"
  PKGS=""
  for p in $WANT; do
    # LC_ALL=C: apt output is translated on non-English systems ("Installationskandidat:")
    # no "| grep -q" here: with pipefail, grep exiting early makes apt-cache die of SIGPIPE (141)
    POLICY="$(LC_ALL=C apt-cache policy "$p" 2>/dev/null || true)"
    if [[ "$POLICY" == *"Candidate: "[0-9]* ]]; then PKGS="$PKGS $p"; else echo "  (skipping unavailable $p)"; fi
  done
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q $PKGS

  # hard requirements – stop here instead of starting a voicebox without audio
  MISSING=""
  [[ "$(ldconfig -p)" == *libportaudio.so.2* ]] || MISSING="$MISSING libportaudio2"
  command -v ffmpeg >/dev/null || MISSING="$MISSING ffmpeg"
  command -v pactl >/dev/null || MISSING="$MISSING pulseaudio-utils(pactl)"
  if [[ -n "$MISSING" ]]; then
    echo "ERROR: required packages are missing:$MISSING"
    echo "Try:  sudo apt-get install -y libportaudio2 ffmpeg pipewire pipewire-pulse pipewire-alsa wireplumber pulseaudio-utils"
    exit 1
  fi

  say "Enabling I2C for the voicebox PCB"
  if command -v raspi-config >/dev/null; then sudo raspi-config nonint do_i2c 0 || true; fi
  for g in audio i2c netdev gpio; do getent group "$g" >/dev/null && sudo usermod -aG "$g" "$USER_NAME"; done

  say "Allowing the web interface on port 80 and services at boot"
  echo "net.ipv4.ip_unprivileged_port_start=80" | sudo tee /etc/sysctl.d/90-kitt.conf >/dev/null
  sudo sysctl -q -p /etc/sysctl.d/90-kitt.conf || true
  sudo loginctl enable-linger "$USER_NAME"

  say "Installing privileged helpers (Wi-Fi, reboot, OS update)"
  sudo install -m 0755 -o root -g root "$REPO/deploy/kitt-os-update" /usr/local/sbin/kitt-os-update
  sudo install -m 0755 -o root -g root "$REPO/deploy/netcheck.sh" /usr/local/sbin/kitt-netcheck
  TMP="$(mktemp)"
  cat > "$TMP" <<EOF
# K.I.T.T. voicebox: allow the web interface to manage Wi-Fi, reboot and update the OS
$USER_NAME ALL=(root) NOPASSWD: /usr/bin/nmcli, /usr/bin/systemctl reboot, /usr/bin/systemctl poweroff, /usr/local/sbin/kitt-os-update
EOF
  sudo visudo -cf "$TMP" >/dev/null && sudo install -m 0440 -o root -g root "$TMP" /etc/sudoers.d/kitt
  rm -f "$TMP"

  say "Wi-Fi setup hotspot fallback"
  sed -e "s#@CONFIG@#$CONF/config.json#" "$REPO/deploy/kitt-netcheck.service" | sudo tee /etc/systemd/system/kitt-netcheck.service >/dev/null
  sudo systemctl daemon-reload
  sudo systemctl enable --now kitt-netcheck.service

  say "Automatic OS security updates"
  printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' | \
    sudo tee /etc/apt/apt.conf.d/20auto-upgrades >/dev/null

  if [[ -n "$NEW_HOSTNAME" ]]; then
    say "Setting hostname to $NEW_HOSTNAME"
    OLD="$(hostname)"
    sudo hostnamectl set-hostname "$NEW_HOSTNAME"
    sudo sed -i "s/\b$OLD\b/$NEW_HOSTNAME/g" /etc/hosts
  fi
fi

# ---------------------------------------------------------------- app part
say "Python environment"
cd "$REPO"
[[ -d .venv ]] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

say "Wake word models"
mkdir -p "$DATA/models" "$DATA/sounds" "$CONF"
OWW="https://github.com/dscripka/openWakeWord/releases/download/v0.5.1"
fetch() {
  [[ -s "$2" ]] && return 0
  curl -fsSL --retry 3 -o "$2.part" "$1" && mv "$2.part" "$2"
}
fetch "$OWW/melspectrogram.onnx" "$DATA/models/melspectrogram.onnx"
fetch "$OWW/embedding_model.onnx" "$DATA/models/embedding_model.onnx"
fetch "$OWW/hey_jarvis_v0.1.onnx" "$DATA/models/hey_jarvis.onnx"
# community "Hey KITT" model (MIT) from the Home Assistant wake word collection
fetch "https://raw.githubusercontent.com/fwartner/home-assistant-wakewords-collection/main/en/hey_kitt/hey_kitt.onnx" \
      "$DATA/models/hey_kitt.onnx" || echo "  could not download hey_kitt – upload it in the web UI"

say "Sounds"
for s in wake sleep; do
  if [[ -f "assets/$s.mp3" && ! -s "$DATA/sounds/$s.wav" ]]; then
    ffmpeg -v error -y -i "assets/$s.mp3" -ar 24000 -ac 1 -sample_fmt s16 "$DATA/sounds/$s.wav" || true
  fi
done

say "Echo cancellation (PipeWire)"
mkdir -p "$HOME/.config/pipewire/pipewire.conf.d"
cp "$REPO/deploy/pipewire-echo-cancel.conf" "$HOME/.config/pipewire/pipewire.conf.d/60-kitt-echo-cancel.conf"

say "Service"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
mkdir -p "$HOME/.config/systemd/user"
sed -e "s#@REPO@#$REPO#g" "$REPO/deploy/kitt.service" > "$HOME/.config/systemd/user/kitt.service"
systemctl --user daemon-reload || true
if [[ $APP_ONLY -eq 0 ]]; then
  systemctl --user enable pipewire.socket pipewire-pulse.socket wireplumber.service 2>/dev/null || true
  systemctl --user restart pipewire.service pipewire-pulse.service wireplumber.service 2>/dev/null || true
  systemctl --user enable kitt.service
  systemctl --user restart kitt.service || true
fi

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
say "Done!"
if [[ $APP_ONLY -eq 0 ]]; then
  echo "Open  http://$(hostname).local  (or http://$IP)  in a browser to finish the setup."
  echo "A reboot is recommended once (I2C + group changes):  sudo reboot"
fi
