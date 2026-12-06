from __future__ import annotations

import sys
import time
from datetime import datetime


def stamp() -> str:
    now = datetime.now()
    return now.strftime("%Y-%m-%d %H:%M:%S") + ".%03d" % (now.microsecond // 1000)


def log(step: str, st: str, msg: str, file=None) -> None:
    line = "[%s | %s | %s]: %s" % (stamp(), step, st, msg)
    fp = file or sys.stderr
    fp.write(line + "\n")
    fp.flush()
