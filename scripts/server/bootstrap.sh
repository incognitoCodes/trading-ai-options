#!/usr/bin/env bash
# Server-side setup for Trading AI. Run as root on Ubuntu 24.04.
# deploy_server.py uploads this to /root/tradingai-deploy and calls it twice:
#   bootstrap.sh prepare   system packages, user, timezone, swap, firewall
#   bootstrap.sh install   OpenD, Python venv, smoke test, systemd timers
# Safe to run again: every step checks what is already there.
set -euo pipefail

STAGE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
USER_NAME=trader
HOME_DIR=/home/$USER_NAME
APP=$HOME_DIR/Trading_AI
VENV=$HOME_DIR/.venvs/trading_ai
OPEND_DIR=/opt/opend
OPEND_CHANGED=0
TOOLS=/opt/tradingai
export DEBIAN_FRONTEND=noninteractive

log()  { printf '  - %s\n' "$*"; }
fail() { printf '\nSERVER SETUP FAILED: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || fail "run as root"
# shellcheck disable=SC1091
[ -f "$STAGE/server.env" ] && . "$STAGE/server.env"

prepare() {
  . /etc/os-release
  case "${VERSION_ID:-}" in
    24.04|24.10|25.04|25.10|26.04) ;;
    *) fail "this needs Ubuntu 24.04 or newer (found ${PRETTY_NAME:-unknown}). Rebuild the server with Ubuntu 24.04 LTS." ;;
  esac

  log "installing system packages"
  apt-get update -qq
  apt-get install -y -qq python3 python3-venv python3-pip rsync ufw \
      unattended-upgrades tzdata ca-certificates >/dev/null

  if ! id "$USER_NAME" >/dev/null 2>&1; then
    log "creating user $USER_NAME"
    useradd -m -s /bin/bash "$USER_NAME"
  fi
  mkdir -p "$APP" "$HOME_DIR/.venvs"
  chown -R "$USER_NAME:$USER_NAME" "$HOME_DIR"

  if [ -n "${SERVER_TZ:-}" ]; then
    log "setting timezone to $SERVER_TZ (same as your Mac)"
    timedatectl set-timezone "$SERVER_TZ" || ln -sf "/usr/share/zoneinfo/$SERVER_TZ" /etc/localtime
  fi

  mem_mb=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
  if [ "$mem_mb" -lt 3000 ] && ! swapon --show | grep -q .; then
    log "adding 2 GB swap (server has ${mem_mb} MB RAM)"
    fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048
    chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
    grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  fi

  log "firewall: allow SSH only (OpenD listens on 127.0.0.1 and is never exposed)"
  ufw allow OpenSSH >/dev/null
  ufw --force enable >/dev/null

  log "turning on automatic security updates"
  dpkg-reconfigure -f noninteractive unattended-upgrades >/dev/null 2>&1 || true
}

configure_opend_xml() {
  # $1 = xml file. Reads account / pwd_md5 from $STAGE/opend.conf.
  python3 - "$1" "$STAGE/opend.conf" <<'PY'
import sys, xml.etree.ElementTree as ET
xml_path, conf_path = sys.argv[1], sys.argv[2]
conf = dict(l.strip().split("=", 1) for l in open(conf_path) if "=" in l)
tree = ET.parse(xml_path)
root = tree.getroot()

def put(tag, value, only_if_present=False):
    el = root.find(tag)
    if el is None:
        if only_if_present:
            return
        el = ET.SubElement(root, tag)
    el.text = value

put("ip", "127.0.0.1")
put("api_port", "11111")
put("login_account", conf["account"])
put("login_pwd_md5", conf["pwd_md5"])
put("telnet_ip", "127.0.0.1")
put("telnet_port", "22222")
put("lang", "en", only_if_present=True)
# Take the live-quote right back if the phone app grabs it.
put("auto_hold_quote_right", "1", only_if_present=True)
pw = root.find("login_pwd")
if pw is not None:
    root.remove(pw)
tree.write(xml_path, encoding="utf-8", xml_declaration=True)
print("  - OpenD settings written to", xml_path)
PY
}

install_opend() {
  if [ ! -f "$STAGE/opend.tar.gz" ]; then
    log "no new OpenD package uploaded; keeping the installed OpenD"
    return
  fi
  log "installing MooMoo OpenD"
  rm -rf /tmp/opend-unpack && mkdir -p /tmp/opend-unpack
  tar -xzf "$STAGE/opend.tar.gz" -C /tmp/opend-unpack
  # Some packages wrap the real one in a second archive.
  find /tmp/opend-unpack -name '*.tar.gz' -exec tar -xzf {} -C /tmp/opend-unpack \; 2>/dev/null || true

  bin=""
  while IFS= read -r f; do
    case "$f" in *GUI*|*gui*) continue ;; esac
    if head -c 4 "$f" | grep -q 'ELF'; then bin="$f"; break; fi
  done < <(find /tmp/opend-unpack -type f \( -name OpenD -o -name FutuOpenD -o -name moomoo_OpenD \) | sort)
  [ -n "$bin" ] || fail "could not find the OpenD program inside the package. Make sure you downloaded the Ubuntu command-line version."

  srcdir=$(dirname "$bin")
  mkdir -p "$(dirname "$OPEND_DIR")"
  rm -rf "$OPEND_DIR.new" && cp -a "$srcdir" "$OPEND_DIR.new"
  # Keep the old XML (has your login) if no new login was given.
  if [ ! -f "$STAGE/opend.conf" ] && [ -d "$OPEND_DIR" ]; then
    for x in "$OPEND_DIR"/*.xml; do [ -f "$x" ] && cp -a "$x" "$OPEND_DIR.new/"; done
  fi
  rm -rf "$OPEND_DIR" && mv "$OPEND_DIR.new" "$OPEND_DIR"
  rm -rf /tmp/opend-unpack
  echo "$OPEND_DIR/$(basename "$bin")" > "$OPEND_DIR/.binary"
  OPEND_CHANGED=1
  chmod +x "$OPEND_DIR/$(basename "$bin")"
}

setup_opend_service() {
  [ -f "$OPEND_DIR/.binary" ] || fail "OpenD is not installed yet. Run the first-time deploy with --opend."
  bin=$(cat "$OPEND_DIR/.binary")
  xml=$(grep -l 'login_account\|api_port' "$OPEND_DIR"/*.xml 2>/dev/null | head -1 || true)
  [ -n "$xml" ] || xml=$(ls "$OPEND_DIR"/*.xml 2>/dev/null | head -1 || true)
  [ -n "$xml" ] || fail "no OpenD settings (.xml) file found in $OPEND_DIR"
  if [ -f "$STAGE/opend.conf" ]; then
    configure_opend_xml "$xml"
    OPEND_CHANGED=1
    shred -u "$STAGE/opend.conf" 2>/dev/null || rm -f "$STAGE/opend.conf"
  fi
  chown -R "$USER_NAME:$USER_NAME" "$OPEND_DIR"
  chmod 600 "$xml"

  cat > /etc/systemd/system/opend.service <<EOF
[Unit]
Description=MooMoo OpenD gateway
Wants=network-online.target
After=network-online.target

[Service]
User=$USER_NAME
WorkingDirectory=$OPEND_DIR
ExecStart=$bin
Restart=always
RestartSec=15
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
EOF
  log "OpenD service written ($bin)"
}

setup_python() {
  log "creating Python environment"
  sudo -u "$USER_NAME" -H python3 -m venv "$VENV"
  sudo -u "$USER_NAME" -H "$VENV/bin/pip" install -q --upgrade pip
  log "installing pinned packages from requirements.lock"
  if ! sudo -u "$USER_NAME" -H "$VENV/bin/pip" install -q -r "$APP/requirements.lock"; then
    log "pinned install failed; trying requirements.txt instead"
    sudo -u "$USER_NAME" -H "$VENV/bin/pip" install -q -r "$APP/requirements.txt"
  fi
  # A python3.11 name too, in case any script asks for it by that name.
  [ -e "$VENV/bin/python3.11" ] || ln -s python3 "$VENV/bin/python3.11"

  log "checking that the code imports cleanly"
  (cd "$APP" && sudo -u "$USER_NAME" -H "$VENV/bin/python3" -c \
    "import research_agents.run_options_daily, research_agents.options_advisor, research_agents.position_manager; print('    imports OK')") \
    || fail "the Trading AI code does not import on the server (see the error above)"
}

setup_timers() {
  install -d -m 755 "$TOOLS"
  install -m 755 "$STAGE/opend_tool.py" "$TOOLS/opend_tool.py"
  install -d -m 700 /etc/tradingai

  # Remove timers from an earlier deploy that are no longer wanted.
  for old in /etc/systemd/system/tradingai-*.timer; do
    [ -e "$old" ] || continue
    name=$(basename "$old" .timer)
    if ! grep -qx "$name" "$STAGE/jobs.txt"; then
      log "removing old schedule $name"
      systemctl disable --now "$name.timer" >/dev/null 2>&1 || true
      rm -f "$old" "/etc/systemd/system/$name.service" "/etc/tradingai/$name.env"
    fi
  done

  for f in "$STAGE"/units/*; do
    case "$f" in
      *.env) install -m 600 "$f" "/etc/tradingai/$(basename "$f")" ;;
      *)     install -m 644 "$f" "/etc/systemd/system/$(basename "$f")" ;;
    esac
  done
  systemctl daemon-reload
  systemctl enable opend.service >/dev/null 2>&1
  if [ "$OPEND_CHANGED" = 1 ] || ! systemctl is-active -q opend.service; then
    systemctl restart opend.service
  fi
  while IFS= read -r name; do
    [ -n "$name" ] || continue
    systemctl enable --now "$name.timer" >/dev/null 2>&1
    log "schedule on: $name"
  done < "$STAGE/jobs.txt"
}

check_mail_port() {
  if timeout 8 bash -c 'exec 3<>/dev/tcp/smtp.gmail.com/587' 2>/dev/null; then
    log "outgoing mail port 587 is open"
  else
    printf '\n  WARNING: this server cannot reach smtp.gmail.com on port 587.\n'
    printf '  Emails will not send. Some providers block mail ports on new servers.\n'
    printf '  Ask the provider to unblock port 587, or use a provider that allows it.\n\n'
  fi
}

install() {
  [ -f "$APP/requirements.lock" ] || fail "Trading_AI code is missing on the server"
  chown -R "$USER_NAME:$USER_NAME" "$APP"
  [ -f "$APP/.env" ] && chmod 600 "$APP/.env"
  mkdir -p "$APP/reports" && chown "$USER_NAME:$USER_NAME" "$APP/reports"
  install_opend
  setup_opend_service
  setup_python
  setup_timers
  check_mail_port
}

case "${1:-}" in
  prepare) prepare ;;
  install) install ;;
  *) echo "usage: $0 prepare|install"; exit 2 ;;
esac
