#!/usr/bin/env bash
# FortiGate SSL-VPN in the background – fully automatic version of vpn.sh.
#
#   ./vpn.sh up       connect (runs in background)
#   ./vpn.sh down     disconnect
#   ./vpn.sh status   is it running?
#   ./vpn.sh logs     follow the log
#
# Settings are read from env/discovery.env at the repo root (override with ENV_FILE),
# then .env / vpn.env next to this script if present (or exported):
#   VPN_HOST   gateway host            (required)
#   VPN_USER   username                (required)
#   VPN_PASS   password                (optional – asked if empty)
#   VPN_PORT   default 443
#
# Differences from vpn.sh:
#   - gateway certificate fingerprint is fetched and saved to vpn.cert automatically
#     (replaced without asking if the gateway's certificate changes)
#   - leftovers from earlier runs are cleaned up before connecting
#   - a failed attempt is retried automatically (except a wrong password)
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="${ENV_FILE:-$DIR/../../env/discovery.env}"
set -a
[[ -f "$ENV_FILE" ]] && source "$ENV_FILE"
[[ -f "$DIR/.env" ]] && source "$DIR/.env"
[[ -f "$DIR/vpn.env" ]] && source "$DIR/vpn.env"
set +a

VPN_PORT="${VPN_PORT:-443}"
CERT_FILE="$DIR/vpn.cert"
PID_FILE="/tmp/vpn.pid"     # same files as vpn.sh, so the two never run at once
LOG_FILE="/tmp/vpn.log"
TRIES=3                     # connection attempts
WAIT=60                     # seconds to wait per attempt

# Real binary. /usr/local/bin/openfortivpn is a NetworkManager wrapper; skip it.
OFV=/usr/bin/openfortivpn
[[ -x "$OFV" ]] || OFV=$(command -v openfortivpn || true)

is_running() { [[ -f "$PID_FILE" ]] && sudo kill -0 "$(cat "$PID_FILE")" 2>/dev/null; }

# pppd < 2.5 must NOT get ipcp-accept-remote, pppd >= 2.5 needs it.
ppp_opt() {
  local v
  v=$(dpkg-query -W -f='${Version}' ppp 2>/dev/null) || return 0
  if dpkg --compare-versions "$v" ge 2.5; then echo "--pppd-accept-remote=1"
  else echo "--pppd-accept-remote=0"; fi
}

# sha256 of the certificate the gateway presents right now (same value openfortivpn prints)
fetch_cert() {
  local sni=()
  [[ "$VPN_HOST" =~ ^[0-9.]+$ ]] || sni=(-servername "$VPN_HOST")
  echo | timeout 10 openssl s_client -connect "$VPN_HOST:$VPN_PORT" "${sni[@]}" 2>/dev/null \
    | openssl x509 -noout -fingerprint -sha256 2>/dev/null \
    | cut -d= -f2 | tr -d ':' | tr 'A-F' 'a-f'
}

save_cert() {   # $1 = fingerprint
  local old=""
  [[ "$1" =~ ^[0-9a-f]{64}$ ]] || return 0
  [[ -f "$CERT_FILE" ]] && old=$(<"$CERT_FILE")
  [[ "$1" == "$old" ]] && return 0
  echo "$1" > "$CERT_FILE"
  if [[ -n "$old" ]]; then echo "… gateway certificate changed – saved new one to vpn.cert"
  else echo "… gateway certificate saved to vpn.cert"; fi
}

# Stop our tunnel (and any leftover openfortivpn) and wait until ppp0 is gone.
stop_tunnel() {
  if [[ -f "$PID_FILE" ]]; then sudo kill "$(cat "$PID_FILE")" 2>/dev/null || true; fi
  rm -f "$PID_FILE"
  for _ in {1..10}; do                      # give it time to log out cleanly
    pgrep -x openfortivpn >/dev/null || break
    sleep 1
  done
  sudo pkill -x openfortivpn 2>/dev/null || true
  for _ in {1..10}; do
    ip link show ppp0 &>/dev/null || break
    sleep 1
  done
}

# One attempt. Returns 0 = up, 1 = failed (retry), 2 = login refused (don't retry).
attempt() {
  local cfg
  # temp config so the password never shows in `ps`
  cfg=$(mktemp); chmod 600 "$cfg"
  printf 'host = %s\nport = %s\nusername = %s\npassword = %s\n' \
    "$VPN_HOST" "$VPN_PORT" "$VPN_USER" "$VPN_PASS" > "$cfg"
  [[ -s "$CERT_FILE" ]] && echo "trusted-cert = $(<"$CERT_FILE")" >> "$cfg"

  # shellcheck disable=SC2046
  sudo nohup "$OFV" -c "$cfg" $(ppp_opt) > "$LOG_FILE" 2>&1 &
  echo $! > "$PID_FILE"

  for _ in $(seq "$WAIT"); do
    sleep 1; echo -n "."
    if grep -q "Tunnel is up and running" "$LOG_FILE" 2>/dev/null; then
      rm -f "$cfg"; return 0
    fi
    is_running || break
  done
  rm -f "$cfg"

  # certificate rejected? take the fingerprint openfortivpn reports and use it next try
  save_cert "$(grep -o 'trusted-cert = [0-9a-f]\{64\}' "$LOG_FILE" | head -1 | awk '{print $3}' || true)"

  grep -qiE "could not authenticate|account.*locked" "$LOG_FILE" && return 2
  return 1
}

up() {
  if is_running; then echo "✓ already running (pid $(cat "$PID_FILE"))"; return; fi

  : "${VPN_HOST:?set VPN_HOST in env/discovery.env}"
  : "${VPN_USER:?set VPN_USER in env/discovery.env}"
  [[ -n "${VPN_PASS:-}" ]] || { read -rsp "VPN password: " VPN_PASS; echo; }

  [[ -n "$OFV" ]] || { echo "… installing openfortivpn"; sudo apt-get install -y openfortivpn; OFV=/usr/bin/openfortivpn; }
  sudo -v   # ask for sudo password now, not in the background

  stop_tunnel                          # clear leftovers from earlier runs
  save_cert "$(fetch_cert || true)"    # first run: save it; later: replace if changed

  local try rc
  for try in $(seq "$TRIES"); do
    echo -n "… connecting (try $try/$TRIES)"
    rc=0; attempt || rc=$?
    echo
    if [[ $rc -eq 0 ]]; then echo "✓ VPN up (pid $(cat "$PID_FILE"))"; return; fi
    stop_tunnel
    if [[ $rc -eq 2 ]]; then
      echo "✗ login refused – check VPN_USER / VPN_PASS (not retrying, to avoid a lockout):"
      tail -n 5 "$LOG_FILE"; exit 1
    fi
    echo "  failed: $(tail -n 1 "$LOG_FILE")"
    [[ $try -lt $TRIES ]] && sleep 5   # let the gateway drop the old session
  done
  echo "✗ VPN failed after $TRIES tries – last log lines:"; tail -n 5 "$LOG_FILE"
  exit 1
}

down() {
  if is_running || pgrep -x openfortivpn >/dev/null; then stop_tunnel; echo "✓ VPN stopped"
  else rm -f "$PID_FILE"; echo "VPN not running"; fi
}

status() {
  if is_running; then echo "✓ running (pid $(cat "$PID_FILE"))"; ip -brief addr show ppp0 2>/dev/null || true
  else echo "✗ not running"; fi
}

case "${1:-}" in
  up) up ;; down) down ;; status) status ;;
  logs) tail -f "$LOG_FILE" ;;
  *) echo "usage: $0 {up|down|status|logs}"; exit 1 ;;
esac
