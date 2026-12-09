#!/bin/bash
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
SRC=$(cd "$(dirname "$0")" && pwd)
HOME_DIR=/opt/sandbox-mcp
log(){ printf '[%s | %s | %s]: %s\n' "$(date '+%Y-%m-%d %H:%M:%S.%3N')" "$1" "$2" "${3:-}"; }

log sandbox-mcp START installing
mkdir -p "$HOME_DIR" /var/lib/sandbox-mcp/images /var/lib/sandbox-mcp/log /var/lib/sandbox-mcp/base /var/lib/sandbox-mcp/workspaces /run/sandbox-mcp
if [[ ! -d $HOME_DIR/venv ]]; then
  python3 -m venv "$HOME_DIR/venv"
fi
"$HOME_DIR/venv/bin/pip" -q install -U pip
"$HOME_DIR/venv/bin/pip" -q install -r "$SRC/requirements.txt"
if [[ ! -f /var/lib/sandbox-mcp/base/alpine.ext4 ]]; then
  log sandbox-mcp FAILED "base image missing: run sudo bash build-image.sh (do not copy a hand-made image)"
  exit 1
fi
if [[ ! -f $HOME_DIR/sandbox-mcp.toml ]]; then
  cp "$SRC/sandbox-mcp.example.toml" "$HOME_DIR/sandbox-mcp.toml"
fi
export SANDBOX_MCP_HOME=$HOME_DIR
export SANDBOX_MCP_CONFIG=$HOME_DIR/sandbox-mcp.toml
export PYTHONPATH=$SRC
PIDFILE=/run/sandbox-mcp/sandbox-mcp.pid
# Re-running the script deploys the current code: stop every old server first (it stops its VMs on SIGTERM).
# pgrep also finds a server whose pid file was lost.
OLD=$( { cat "$PIDFILE" 2>/dev/null || true; pgrep -f "$HOME_DIR/venv/bin/python -m sandbox_mcp\$" || true; } | sort -u | tr '\n' ' ')
for pid in $OLD; do
  kill -0 "$pid" 2>/dev/null || continue
  log sandbox-mcp START "stopping old server pid $pid"
  kill -TERM "$pid"
  for _ in $(seq 1 20); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
  if kill -0 "$pid" 2>/dev/null; then
    log sandbox-mcp FAILED "old server pid $pid did not stop within 10s"
    exit 1
  fi
  log sandbox-mcp DONE "stopped old server pid $pid"
done
rm -f "$PIDFILE"
log admin START "admin key check"
"$HOME_DIR/venv/bin/python" -m sandbox_mcp.admin init
log admin DONE "admin key check"
log tls START "certificate fingerprint"
FP=$("$HOME_DIR/venv/bin/python" -m sandbox_mcp.tls | tail -n 1)
echo "TLS fingerprint (paste it into TecAdRiseBot Settings > Connectors > Sandbox MCP):"
echo "$FP"
log tls DONE "certificate fingerprint"
log sandbox-mcp START listening
setsid "$HOME_DIR/venv/bin/python" -m sandbox_mcp >>/var/lib/sandbox-mcp/log/sandbox-mcp.out 2>&1 </dev/null &
echo $! > "$PIDFILE"
disown || true
sleep 2
if ! kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  rm -f "$PIDFILE"
  log sandbox-mcp FAILED "server exited right after start, last log lines:"
  tail -n 5 /var/lib/sandbox-mcp/log/sandbox-mcp.out
  exit 1
fi
log sandbox-mcp DONE "pid $(cat "$PIDFILE")"
