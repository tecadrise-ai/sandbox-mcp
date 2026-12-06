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
    "--user-data-dir=/home/agent/.chromium about:blank >/tmp/chromium.log 2>&1 &"
)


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
        if os.path.isfile(desk):
            text = open(desk, encoding="utf-8", errors="replace").read()
            if "remote-debugging-port=9222" in text:
                import re

                text2 = re.sub(
                    r"chromium[^\n]*(?:\n[^\n]*)?about:blank[^\n]*",
                    CHROMIUM_LINE,
                    text,
                    count=1,
                )
                if text2 == text:
                    text2 = text.replace(
                        "--remote-debugging-port=9222",
                        "--disable-gpu --disable-dev-shm-usage --disable-features=site-per-process "
                        "--remote-debugging-port=9222 --remote-allow-origins=*",
                        1,
                    )
                open(desk, "w", encoding="utf-8").write(text2)
        log("inject", "DONE", "init+helper")
    finally:
        if mounted:
            subprocess.call(["umount", "-l", mnt])
        try:
            os.rmdir(mnt)
        except OSError:
            pass
