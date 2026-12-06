from __future__ import annotations

import os
import shutil
import subprocess
import tempfile

from sandbox_mcp.logutil import log

PKG = os.path.dirname(os.path.abspath(__file__))
GUEST = os.path.join(PKG, "guest")

CHROMIUM_LINE = (
    "chromium --no-sandbox --no-first-run --disable-gpu --disable-dev-shm-usage "
    "--disable-features=site-per-process --remote-debugging-address=127.0.0.1 "
    "--remote-debugging-port=9222 --remote-allow-origins=* "
    "--user-data-dir=/tmp/chromium-user about:blank >/tmp/chromium.log 2>&1 &"
)

START_DESKTOP = """#!/bin/sh
export DISPLAY=:0 HOME=/home/agent
mkdir -p /tmp/.X11-unix
Xvfb :0 -screen 0 1280x720x24 >/tmp/xvfb.log 2>&1 &
sleep 2
openbox >/tmp/openbox.log 2>&1 &
x11vnc -display :0 -forever -shared -nopw -listen 0.0.0.0 -rfbport 5900 >/tmp/vnc.log 2>&1 &
sleep 1
rm -f /home/agent/.chromium/SingletonLock /home/agent/.chromium/SingletonSocket /home/agent/.chromium/SingletonCookie
%s
""" % CHROMIUM_LINE


def _run(cmd: list[str]) -> None:
    subprocess.check_call(cmd)


def inject_image(image: str) -> None:
    log("inject", "START", image)
    mnt = tempfile.mkdtemp(prefix="sbx-mnt-")
    mounted = False
    try:
        _run(["mount", "-o", "loop", image, mnt])
        mounted = True
        os.makedirs(os.path.join(mnt, "usr/local/bin"), exist_ok=True)
        os.makedirs(os.path.join(mnt, "workspace"), exist_ok=True)
        for name in ("sbx-agent.py", "sbx-browser.js"):
            shutil.copy2(os.path.join(GUEST, name), os.path.join(mnt, "usr/local/bin", name))
            os.chmod(os.path.join(mnt, "usr/local/bin", name), 0o755)
        shutil.copy2(os.path.join(GUEST, "init.sh"), os.path.join(mnt, "init"))
        os.chmod(os.path.join(mnt, "init"), 0o755)
        desk = os.path.join(mnt, "usr/local/bin/start-desktop.sh")
        open(desk, "w", encoding="utf-8").write(START_DESKTOP)
        os.chmod(desk, 0o755)
        log("inject", "DONE", "init+helper")
    finally:
        if mounted:
            subprocess.call(["umount", "-l", mnt])
        try:
            os.rmdir(mnt)
        except OSError:
            pass
