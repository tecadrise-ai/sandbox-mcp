#!/bin/bash
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
SRC=$(cd "$(dirname "$0")" && pwd)
HOME_DIR=/opt/sandbox-mcp
log(){ printf '[%s | %s | %s]: %s\n' "$(date '+%Y-%m-%d %H:%M:%S.%3N')" "$1" "$2" "${3:-}"; }

log sandbox-mcp START installing
mkdir -p "$HOME_DIR" /var/lib/sandbox-mcp/images /var/lib/sandbox-mcp/log /var/lib/sandbox-mcp/base /run/sandbox-mcp
if [[ ! -d $HOME_DIR/venv ]]; then
  python3 -m venv "$HOME_DIR/venv"
fi
"$HOME_DIR/venv/bin/pip" -q install -U pip
"$HOME_DIR/venv/bin/pip" -q install -r "$SRC/requirements.txt"
if [[ ! -f /var/lib/sandbox-mcp/base/alpine.ext4 ]]; then
  src_img=${SBX_BASE_IMAGE:-}
  if [[ -z $src_img || ! -f $src_img ]]; then
    log sandbox-mcp FAILED "base image missing: set SBX_BASE_IMAGE to a prepared Alpine ext4"
    exit 1
  fi
  cp --sparse=always "$src_img" /var/lib/sandbox-mcp/base/alpine.ext4
fi
if [[ ! -f $HOME_DIR/sandbox-mcp.toml ]]; then
  cp "$SRC/sandbox-mcp.example.toml" "$HOME_DIR/sandbox-mcp.toml"
fi
export SANDBOX_MCP_HOME=$HOME_DIR
export SANDBOX_MCP_CONFIG=$HOME_DIR/sandbox-mcp.toml
export PYTHONPATH=$SRC
if [[ -f /run/sandbox-mcp/sandbox-mcp.pid ]] && kill -0 "$(cat /run/sandbox-mcp/sandbox-mcp.pid)" 2>/dev/null; then
  log sandbox-mcp DONE already-running
  exit 0
fi
log sandbox-mcp START listening
setsid "$HOME_DIR/venv/bin/python" -m sandbox_mcp >>/var/lib/sandbox-mcp/log/sandbox-mcp.out 2>&1 </dev/null &
echo $! > /run/sandbox-mcp/sandbox-mcp.pid
disown || true
log sandbox-mcp DONE "pid $(cat /run/sandbox-mcp/sandbox-mcp.pid)"
