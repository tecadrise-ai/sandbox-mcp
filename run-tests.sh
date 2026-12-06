#!/bin/bash
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
SRC=$(cd "$(dirname "$0")" && pwd)
HOME_DIR=/opt/sandbox-mcp
log(){ printf '[%s | %s | %s]: %s\n' "$(date '+%Y-%m-%d %H:%M:%S.%3N')" "$1" "$2" "${3:-}"; }

log tests START
mkdir -p "$HOME_DIR" /var/lib/sandbox-mcp/images /var/lib/sandbox-mcp/log /var/lib/sandbox-mcp/base /run/sandbox-mcp /run/sandbox-mcp-test
mkdir -p "$SRC/tests/sandbox/logs" "$SRC/tests/sandbox/workspaces/agent-a" "$SRC/tests/sandbox/workspaces/agent-b"
if [[ ! -d $HOME_DIR/venv ]]; then
  python3 -m venv "$HOME_DIR/venv"
fi
"$HOME_DIR/venv/bin/pip" -q install -U pip
"$HOME_DIR/venv/bin/pip" -q install -r "$SRC/requirements.txt"
if [[ ! -f /var/lib/sandbox-mcp/base/alpine.ext4 ]]; then
  if [[ -z ${SBX_BASE_IMAGE:-} || ! -f ${SBX_BASE_IMAGE:-} ]]; then
    log tests FAILED "base image missing: set SBX_BASE_IMAGE to a prepared Alpine ext4"
    exit 1
  fi
  cp --sparse=always "$SBX_BASE_IMAGE" /var/lib/sandbox-mcp/base/alpine.ext4
fi
export PYTHONPATH=$SRC
export SANDBOX_MCP_HOME=$HOME_DIR
cd "$SRC"
set +e
"$HOME_DIR/venv/bin/python" -m pytest tests/sandbox --tb=short -v
rc=$?
set -e
log tests DONE "pytest_exit=$rc"
exit $rc
