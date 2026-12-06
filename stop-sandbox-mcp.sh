#!/bin/bash
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
if [[ -f /run/sandbox-mcp/sandbox-mcp.pid ]]; then
  kill "$(cat /run/sandbox-mcp/sandbox-mcp.pid)" 2>/dev/null || true
  rm -f /run/sandbox-mcp/sandbox-mcp.pid
fi
pkill -f '/opt/sandbox-mcp/venv/bin/python -m sandbox_mcp' 2>/dev/null || true
echo stopped
