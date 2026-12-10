from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time

from sandbox_mcp.vm import _kill_stale


def _wait_dead(proc: subprocess.Popen, timeout: float = 5.0) -> bool:
    try:
        proc.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        return False


def test_sigterm_runs_shutdown_hook_before_exit(tmp_path):
    marker = tmp_path / "stopped"
    script = textwrap.dedent(
        f"""
        from sandbox_mcp.__main__ import serve

        async def app(scope, receive, send):
            if scope["type"] == "lifespan":
                while True:
                    msg = await receive()
                    if msg["type"] == "lifespan.startup":
                        await send({{"type": "lifespan.startup.complete"}})
                    else:
                        await send({{"type": "lifespan.shutdown.complete"}})
                        return

        serve(app, "127.0.0.1", 0, lambda: open({str(marker)!r}, "w").write("ok"))
        """
    )
    env = dict(os.environ, PYTHONPATH=os.getcwd())
    proc = subprocess.Popen([sys.executable, "-c", script], env=env)
    time.sleep(2)
    proc.send_signal(signal.SIGTERM)
    assert _wait_dead(proc)
    assert marker.read_text() == "ok"


def test_kill_stale_stops_leftover_process_of_this_run_dir(tmp_path):
    run_dir = str(tmp_path / "agent-x")
    os.makedirs(run_dir)
    proc = subprocess.Popen(["sh", "-c", "sleep 60", run_dir])
    with open(os.path.join(run_dir, "ch.pid"), "w") as f:
        f.write(str(proc.pid))
    _kill_stale(run_dir)
    assert _wait_dead(proc)
    assert not os.path.exists(os.path.join(run_dir, "ch.pid"))


def test_kill_stale_leaves_unrelated_process_alone(tmp_path):
    run_dir = str(tmp_path / "agent-y")
    os.makedirs(run_dir)
    proc = subprocess.Popen(["sleep", "60"])
    try:
        with open(os.path.join(run_dir, "vfs.sock.pid"), "w") as f:
            f.write(str(proc.pid))
        _kill_stale(run_dir)
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait()
