#!/bin/bash
# Runs as root (kitt-netcheck.service). If no Wi-Fi/Ethernet connection comes up,
# open a setup hotspot so the voicebox can be configured from a phone:
#   join "KITT-Setup" and browse to http://10.42.0.1
CONFIG="${1:-}"
CON=kitt-setup
IFACE="$(nmcli -t -f DEVICE,TYPE device | awk -F: '$2=="wifi"{print $1; exit}')"
IFACE="${IFACE:-wlan0}"

cfg() {  # cfg <key> <default>
  python3 - "$CONFIG" "$1" "$2" <<'EOF' 2>/dev/null || echo "$3"
import json, sys
try:
    print(json.load(open(sys.argv[1]))["network"][sys.argv[2]] or sys.argv[3])
except Exception:
    print(sys.argv[3])
EOF
}
online() { nmcli -t -f NAME,TYPE connection show --active | grep -v "^$CON:" | grep -qE ':(802-11-wireless|802-3-ethernet)$'; }
hotspot_up() { nmcli -t -f NAME connection show --active | grep -qx "$CON"; }
has_known_wifi() { nmcli -t -f NAME,TYPE connection show | grep -v "^$CON:" | grep -q ':802-11-wireless$'; }
clients() { iw dev "$IFACE" station dump 2>/dev/null | grep -c '^Station'; }

start_hotspot() {
  local ssid pass
  ssid="$(cfg hotspot_ssid KITT-Setup)"
  pass="$(cfg hotspot_password kitt-setup)"
  [ ${#pass} -lt 8 ] && pass="kitt-setup"
  echo "no network – starting setup hotspot '$ssid'"
  nmcli device wifi rescan ifname "$IFACE" >/dev/null 2>&1; sleep 6   # cache a scan for the web UI
  nmcli connection delete "$CON" >/dev/null 2>&1
  nmcli device wifi hotspot ifname "$IFACE" con-name "$CON" ssid "$ssid" password "$pass" && \
    nmcli connection modify "$CON" connection.autoconnect no
  HOTSPOT_SINCE=$(date +%s)
}

sleep 45   # give NetworkManager time to join known networks at boot
DOWN_SINCE=0
HOTSPOT_SINCE=0
while true; do
  now=$(date +%s)
  if hotspot_up; then
    # nobody configured anything for 10 minutes: try the known networks again
    if (( now - HOTSPOT_SINCE > 600 )) && [ "$(clients)" = "0" ] && has_known_wifi; then
      echo "hotspot idle – retrying known networks"
      nmcli connection down "$CON" >/dev/null 2>&1
      DOWN_SINCE=$now
      sleep 60
    fi
  elif online; then
    DOWN_SINCE=0
  else
    (( DOWN_SINCE == 0 )) && DOWN_SINCE=$now
    if (( now - DOWN_SINCE > 90 )); then start_hotspot; DOWN_SINCE=0; fi
  fi
  sleep 15
done
