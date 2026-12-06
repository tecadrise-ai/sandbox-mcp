from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from sandbox_mcp.logutil import log

LOG_DIR = os.path.join(os.path.dirname(__file__), "logs")
os.makedirs(LOG_DIR, exist_ok=True)
_LOG_FP = open(os.path.join(LOG_DIR, "pytest.log"), "a", encoding="utf-8")


@pytest.fixture(autouse=True)
def _log_test(request):
    log("pytest", "START", request.node.name, file=_LOG_FP)
    yield
    log("pytest", "DONE", request.node.name, file=_LOG_FP)
