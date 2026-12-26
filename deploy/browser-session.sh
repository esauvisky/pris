#!/usr/bin/env bash
# Persistent headed Chromium for the agent: Xvfb + Chromium (CDP) + x11vnc + noVNC.
# PRIS_ROOT is required (pris-browser.service sets it). The ports are fixed: config.json
# browser.cdp_url / browser.novnc_url and the iptables rule in the unit name the same ones.
set -euo pipefail
umask 077

DISPLAY_NUM=99
CDP_PORT=9222
VNC_PORT=5900
NOVNC_PORT=6080
SCREEN=1600x1000x24
CONFIG="$PRIS_ROOT/config.json"
PROFILE_DIR="$PRIS_ROOT/data/browser-profile"
LOG_DIR="$PRIS_ROOT/data/logs/browser-session"
RUN_DIR="$PRIS_ROOT/data/run"
NOVNC_DIR="$PRIS_ROOT/vendor/noVNC"
VENV_PY="$PRIS_ROOT/.venv/bin/python"
XAUTH_FILE="$RUN_DIR/Xauthority"
VNC_PASSWD_FILE="$RUN_DIR/vncpasswd"

mkdir -p "$PROFILE_DIR" "$LOG_DIR" "$RUN_DIR"
chmod 700 "$PROFILE_DIR" "$RUN_DIR"

pidfile() { echo "$RUN_DIR/$1.pid"; }
# kill -0 failing is the answer ("not running"), so its message is not an error to show
running() { local pf; pf="$(pidfile "$1")"; [[ -s "$pf" ]] && kill -0 "$(cat "$pf")" 2>/dev/null; }
# true only when the process started here owns the listening socket; another listener on the port does not count
listens() { [[ "$(ss -Hltnp "sport = :$2")" == *"pid=$(cat "$(pidfile "$1")"),"* ]]; }

die() {
  echo "$1 $2; log:" >&2
  tail -80 "$LOG_DIR/$1.log" >&2
  exit 1
}

start_one() {
  local name="$1"; shift
  if running "$name"; then
    echo "$name already running pid=$(cat "$(pidfile "$name")")"
    return 0
  fi
  echo "starting $name"
  nohup "$@" >"$LOG_DIR/$name.log" 2>&1 &
  echo $! >"$(pidfile "$name")"
}

# await NAME PROBE...: poll PROBE until it succeeds. The process exiting, or 20 s without success, is fatal.
await() {
  local name="$1"; shift
  local err deadline=$((SECONDS + 20))
  until err="$("$@" 2>&1 >/dev/null)"; do
    running "$name" || die "$name" "exited during start"
    (( SECONDS < deadline )) || die "$name" "not ready after 20s (probe '$*': $err)"
    sleep 0.1
  done
}

start() {
  export DISPLAY=":$DISPLAY_NUM" XAUTHORITY="$XAUTH_FILE"

  if ! running Xvfb; then
    # fresh cookie for the new X server, passed on stdin so it is never in an argv
    : >"$XAUTH_FILE"
    printf 'add %s . %s\n' "$DISPLAY" "$(mcookie)" | xauth -f "$XAUTH_FILE" source -
  fi
  start_one Xvfb Xvfb "$DISPLAY" -screen 0 "$SCREEN" -nolisten tcp -auth "$XAUTH_FILE"
  await Xvfb xdpyinfo

  start_one chromium chromium \
    --remote-debugging-address=127.0.0.1 \
    --remote-debugging-port="$CDP_PORT" \
    --user-data-dir="$PROFILE_DIR" \
    --no-first-run \
    --no-default-browser-check \
    --no-sandbox \
    --disable-blink-features=AutomationControlled \
    --disable-dev-shm-usage \
    --window-size=1600,1000 \
    about:blank
  await chromium listens chromium "$CDP_PORT"
  await chromium curl -fsS --max-time 3 "http://127.0.0.1:$CDP_PORT/json/version"
  echo "ready: CDP http://127.0.0.1:$CDP_PORT"

  # browser.vnc_password is optional: null means no password, and then the network must keep strangers out.
  local vnc_auth=(-rfbauth "$VNC_PASSWD_FILE")
  if [[ "$(jq -r '.browser.vnc_password == null' "$CONFIG")" == true ]]; then
    vnc_auth=(-nopw)
    rm -f "$VNC_PASSWD_FILE"
  elif ! running x11vnc; then
    # rfbauth file from browser.vnc_password. "x11vnc -storepasswd FILE" reads password, password again
    # and "y" from stdin, so the password is never in an argv. VNC passwords are at most 8 bytes, so
    # reject empty or >8-byte values explicitly rather than truncating by characters.
    jq -r '.browser.vnc_password
           | if type != "string" or utf8bytelength == 0 then
               error("browser.vnc_password must be a non-empty string")
             elif utf8bytelength > 8 then
               error("browser.vnc_password must be at most 8 UTF-8 bytes (got \(utf8bytelength))")
             else "\(.)\n\(.)\ny" end' "$CONFIG" \
      | x11vnc -storepasswd "$VNC_PASSWD_FILE" >/dev/null
  fi
  # NumLock is off in Xvfb, so keypad digits would arrive as End/Down/PgDn: map them to the plain digits.
  start_one x11vnc x11vnc -display "$DISPLAY" -auth "$XAUTH_FILE" -localhost -forever -shared \
    "${vnc_auth[@]}" -rfbport "$VNC_PORT" \
    -remap KP_0-0,KP_1-1,KP_2-2,KP_3-3,KP_4-4,KP_5-5,KP_6-6,KP_7-7,KP_8-8,KP_9-9
  await x11vnc listens x11vnc "$VNC_PORT"

  # Only the noVNC page itself may open the socket: any other site open in a browser on the network could
  # otherwise connect through it, since browsers do not apply the same-origin policy to WebSockets.
  local origin
  origin="$(jq -er '.browser.novnc_url | capture("^(?<o>https?://[^/]+)").o' "$CONFIG")"
  start_one novnc "$VENV_PY" -m websockify --web "$NOVNC_DIR" \
    --auth-plugin ExpectOrigin --auth-source "$origin" "0.0.0.0:$NOVNC_PORT" "127.0.0.1:$VNC_PORT"
  await novnc listens novnc "$NOVNC_PORT"
  await novnc curl -fsS --max-time 3 "http://127.0.0.1:$NOVNC_PORT/vnc.html"
  echo "ready: noVNC on port $NOVNC_PORT, opened only from $origin"
}

stop() {
  local name pf pid deadline
  # chromium goes before Xvfb and gets time to flush its profile; SIGKILL only after the deadline
  for name in novnc x11vnc chromium Xvfb; do
    pf="$(pidfile "$name")"
    if running "$name"; then
      pid="$(cat "$pf")"
      echo "stopping $name pid=$pid"
      # ESRCH if the process exited between running() and kill(); real errors (e.g. EPERM) still abort
      kill "$pid" || ! running "$name"
      deadline=$((SECONDS + 10))
      while running "$name"; do
        if (( SECONDS >= deadline )); then
          echo "$name pid=$pid ignored SIGTERM for 10s, sending SIGKILL" >&2
          kill -9 "$pid" || ! running "$name"
          break
        fi
        sleep 0.1
      done
    fi
    rm -f "$pf"
  done
}

status() {
  local name
  for name in Xvfb chromium x11vnc novnc; do
    if running "$name"; then echo "$name: running pid=$(cat "$(pidfile "$name")")"; else echo "$name: stopped"; fi
  done
  curl -fsS --max-time 3 "http://127.0.0.1:$CDP_PORT/json/version" | jq .
}

if (( $# != 1 )); then
  echo "usage: $0 {start|stop|restart|status}" >&2
  exit 2
fi
case "$1" in
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  status) status ;;
  *) echo "usage: $0 {start|stop|restart|status}" >&2; exit 2 ;;
esac
