from __future__ import annotations

import os
import signal
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field

from sandbox_mcp.config import Config
from sandbox_mcp.inject import inject_image
from sandbox_mcp.limits import can_start
from sandbox_mcp.logutil import log
from sandbox_mcp.registry import Agent
from sandbox_mcp.vsock import call_helper, connect_vsock, wait_helper


def _rss_mb(pid: int) -> int | None:
    try:
        with open("/proc/%s/status" % pid, encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    kb = int(line.split()[1])
                    return int(round(kb / 1024.0))
    except (OSError, ValueError):
        return None
    return None


def _alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False



def _cmdline(pid: int) -> str:
    try:
        with open("/proc/%s/cmdline" % pid, "rb") as f:
            return f.read().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        return ""


def _kill_stale(run_dir: str) -> None:
    """Stop a VM or virtiofsd left over from an earlier server for this agent.

    Only a live process whose command line names run_dir is touched, so a reused pid is never killed.
    """
    for name in ("ch.pid", "vfs.sock.pid"):
        path = os.path.join(run_dir, name)
        try:
            with open(path, encoding="utf-8") as f:
                pid = int(f.read().strip())
        except (OSError, ValueError):
            continue
        if _alive(pid) and run_dir in _cmdline(pid):
            log("vm", "START", "stopping leftover pid %s for %s" % (pid, run_dir))
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.kill(pid, sig)
                except OSError:
                    break
                for _ in range(20):
                    if not (_alive(pid) and run_dir in _cmdline(pid)):
                        break
                    time.sleep(0.1)
                if not (_alive(pid) and run_dir in _cmdline(pid)):
                    break
            log("vm", "DONE", "stopped leftover pid %s" % pid)
        try:
            os.remove(path)
        except OSError:
            pass

@dataclass
class Runtime:
    agent_id: str
    pid: int
    vfs_pid: int
    slot: int
    cid: int
    started: float
    vcpu: int
    ram_mb: int
    vnc_port: int
    network: bool
    vsock: str
    run_dir: str
    tap: str = ""
    helper_s: float = 0.0
    stop_event: threading.Event = field(default_factory=threading.Event)
    vnc_thread: threading.Thread | None = None


class Manager:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.running: dict[str, Runtime] = {}
        self._used_slots: set[int] = set()
        self.last_used: dict[str, float] = {}
        self.busy: dict[str, int] = {}
        self._reaper: threading.Thread | None = None

    def _alloc_slot(self) -> int:
        for i in range(self.cfg.max_vms):
            if i not in self._used_slots:
                self._used_slots.add(i)
                return i
        raise RuntimeError("no slot")

    def totals(self) -> tuple[int, int]:
        n = 0
        ram = 0
        dead = []
        for aid, rt in list(self.running.items()):
            if _alive(rt.pid):
                n += 1
                ram += rt.ram_mb
            else:
                dead.append(aid)
        for aid in dead:
            self._forget(aid)
        return n, ram

    def _forget(self, agent_id: str) -> None:
        rt = self.running.pop(agent_id, None)
        if rt:
            self._used_slots.discard(rt.slot)

    def base_path(self, agent: Agent) -> str:
        if agent.base:
            return os.path.join(os.path.dirname(os.path.abspath(self.cfg.base_image)), agent.base + ".ext4")
        return self.cfg.base_image

    def disk_path(self, agent: Agent) -> str:
        return agent.image or os.path.join(self.cfg.images_dir, agent.agent_id + ".ext4")

    def ensure_image(self, agent: Agent) -> str:
        path = self.disk_path(agent)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if not os.path.isfile(path):
            base = self.base_path(agent)
            if not os.path.isfile(base):
                raise FileNotFoundError("base_image missing: %s" % base)
            log("image", "START", "sparse copy %s from %s" % (path, os.path.basename(base)))
            subprocess.check_call(["cp", "--sparse=always", base, path])
            log("image", "DONE", path)
        inject_image(path)
        return path

    def start(self, agent: Agent) -> dict:
        already = False
        slot = -1
        with self.lock:
            rt = self.running.get(agent.agent_id)
            if rt and _alive(rt.pid):
                already = True
            else:
                if rt:
                    self._forget(agent.agent_id)
                n, ram = self.totals()
                err = can_start(n, ram, agent.ram_mb, self.cfg.max_vms, self.cfg.total_ram_mb)
                if err:
                    raise RuntimeError(err)
                slot = self._alloc_slot()
        if already:
            return self.status(agent)
        try:
            return self._boot(agent, slot)
        except Exception:
            with self.lock:
                self._used_slots.discard(slot)
            raise

    def _boot(self, agent: Agent, slot: int) -> dict:
        t0 = time.time()
        image = self.ensure_image(agent)
        run_dir = os.path.join(self.cfg.run_dir, agent.agent_id)
        os.makedirs(run_dir, exist_ok=True)
        _kill_stale(run_dir)
        vfs_sock = os.path.join(run_dir, "vfs.sock")
        vsock = os.path.join(run_dir, "vsock.sock")
        serial = os.path.join(run_dir, "serial.log")
        for p in (vfs_sock, vsock):
            try:
                os.remove(p)
            except OSError:
                pass
        open(serial, "w").close()
        shared_dir = agent.workspace
        ro_mount = os.path.join(run_dir, "ws_ro")
        if agent.workspace_ro:
            os.makedirs(ro_mount, exist_ok=True)
            subprocess.run(["umount", "-l", ro_mount], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            r1 = subprocess.run(["mount", "--bind", agent.workspace, ro_mount], capture_output=True, text=True)
            r2 = subprocess.run(["mount", "-o", "remount,ro,bind", ro_mount], capture_output=True, text=True) if r1.returncode == 0 else r1
            if r1.returncode == 0 and r2.returncode == 0:
                shared_dir = ro_mount
            else:
                log("vm", "WARN", "ro bind mount failed for %s: %s" % (agent.agent_id, (r2.stderr or "").strip()))
        vfs = subprocess.Popen(
            [
                self.cfg.virtiofsd_bin,
                "--socket-path",
                vfs_sock,
                "--shared-dir",
                shared_dir,
                "--cache",
                "auto",
                "--sandbox",
                "none",
                "--announce-submounts",
            ],
            stdout=open(os.path.join(run_dir, "virtiofsd.log"), "w"),
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        for _ in range(40):
            if os.path.exists(vfs_sock):
                break
            time.sleep(0.1)
        if not os.path.exists(vfs_sock):
            vfs.kill()
            raise RuntimeError("virtiofsd socket missing")
        tap = ""
        net_args: list[str] = []
        cmdline = "console=ttyS0 reboot=k panic=1 pci=on root=/dev/vda rw init=/init"
        if agent.workspace_ro:
            cmdline += " sbx_ws_ro=1"
        if agent.network:
            tap, host_ip, guest_ip, gw = _setup_tap(slot)
            mac = "06:00:ac:10:%02x:02" % (10 + slot)
            net_args = ["--net", "tap=%s,mac=%s" % (tap, mac)]
            cmdline += " sbx_ip=%s sbx_gw=%s" % (guest_ip, gw)
        cid = 3 + slot
        ch_cmd = [
            self.cfg.ch_bin,
            "--cpus",
            "boot=%s" % agent.vcpu,
            "--memory",
            "size=%sM,shared=on" % agent.ram_mb,
            "--kernel",
            self.cfg.kernel,
            "--disk",
            "path=%s,image_type=raw" % image,
            "--fs",
            "tag=hostshare,socket=%s" % vfs_sock,
            "--vsock",
            "cid=%s,socket=%s" % (cid, vsock),
            "--cmdline",
            cmdline,
            "--serial",
            "file=%s" % serial,
            "--console",
            "off",
            "--seccomp",
            "false",
        ] + net_args
        log("vm", "START", "agent=%s slot=%s cid=%s" % (agent.agent_id, slot, cid))
        ch = subprocess.Popen(
            ch_cmd,
            stdout=open(os.path.join(run_dir, "ch.log"), "w"),
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        open(os.path.join(run_dir, "ch.pid"), "w").write(str(ch.pid))
        rt = Runtime(
            agent_id=agent.agent_id,
            pid=ch.pid,
            vfs_pid=vfs.pid,
            slot=slot,
            cid=cid,
            started=t0,
            vcpu=agent.vcpu,
            ram_mb=agent.ram_mb,
            vnc_port=agent.vnc_port,
            network=agent.network,
            vsock=vsock,
            run_dir=run_dir,
            tap=tap,
        )
        rt.vnc_thread = threading.Thread(
            target=_vnc_forward_loop, args=(rt,), daemon=True, name="vnc-" + agent.agent_id
        )
        rt.vnc_thread.start()
        try:
            helper_s = wait_helper(vsock, timeout_s=60.0)
        except Exception as e:
            self.stop(agent.agent_id)
            raise RuntimeError("helper wait failed: %s" % e)
        rt.helper_s = helper_s
        with self.lock:
            self.running[agent.agent_id] = rt
            self.last_used[agent.agent_id] = time.time()
        log("vm", "DONE", "agent=%s helper_s=%.2f pid=%s" % (agent.agent_id, helper_s, ch.pid))
        return self.status(agent)

    def stop(self, agent_id: str) -> dict:
        with self.lock:
            rt = self.running.get(agent_id)
        if not rt:
            log("vm", "DONE", "stop idempotent %s" % agent_id)
            return {"running": False, "agent_id": agent_id}
        rt.stop_event.set()
        for pid in (rt.pid, rt.vfs_pid):
            if _alive(pid):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
        time.sleep(0.4)
        for pid in (rt.pid, rt.vfs_pid):
            if _alive(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        if rt.tap:
            _teardown_tap(rt.tap, rt.slot)
        ro_mount = os.path.join(self.cfg.run_dir, agent_id, "ws_ro")
        if os.path.isdir(ro_mount):
            subprocess.run(["umount", "-l", ro_mount], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with self.lock:
            self._forget(agent_id)
        log("vm", "DONE", "stopped %s" % agent_id)
        return {"running": False, "agent_id": agent_id}

    def status(self, agent: Agent) -> dict:
        with self.lock:
            rt = self.running.get(agent.agent_id)
        running = bool(rt and _alive(rt.pid))
        if not running:
            return {
                "running": False,
                "agent_id": agent.agent_id,
                "vcpu": agent.vcpu,
                "ram_mb": agent.ram_mb,
                "network": "on" if agent.network else "off",
                "vnc": "127.0.0.1:%s" % agent.vnc_port,
            }
        return {
            "running": True,
            "agent_id": agent.agent_id,
            "pid": rt.pid,
            "uptime": int(time.time() - rt.started),
            "vcpu": rt.vcpu,
            "ram_mb": rt.ram_mb,
            "rss_mb": _rss_mb(rt.pid),
            "vnc": "127.0.0.1:%s" % rt.vnc_port,
            "network": "on" if rt.network else "off",
            "helper_ready_s": round(rt.helper_s, 2),
        }

    def helper(self, agent_id: str, req: dict, timeout: float) -> dict:
        with self.lock:
            rt = self.running.get(agent_id)
        if not rt or not _alive(rt.pid):
            raise RuntimeError("VM is not running")
        self.last_used[agent_id] = time.time()
        self.busy[agent_id] = self.busy.get(agent_id, 0) + 1
        try:
            return call_helper(rt.vsock, req, timeout=timeout)
        finally:
            self.busy[agent_id] = self.busy.get(agent_id, 1) - 1
            self.last_used[agent_id] = time.time()

    def reap_idle(self, agents: list[Agent], now: float | None = None) -> list[str]:
        """Stop VMs unused for longer than their agent's idle_minutes (0 = never)."""
        now = time.time() if now is None else now
        limits = {a.agent_id: a.idle_minutes for a in agents}
        stopped = []
        for aid in list(self.running.keys()):
            mins = limits.get(aid, 0)
            last = self.last_used.get(aid)
            if self.busy.get(aid, 0) > 0:
                continue
            if mins > 0 and last is not None and now - last > mins * 60:
                log("idle", "START", "agent=%s idle %ds > %dm, stopping" % (aid, int(now - last), mins))
                try:
                    self.stop(aid)
                    stopped.append(aid)
                    self.last_used.pop(aid, None)
                except Exception as e:
                    log("idle", "FAILED", "stop %s %s" % (aid, e))
        return stopped

    def start_reaper(self, load, interval_s: float = 30.0) -> None:
        """Background thread that calls reap_idle every interval_s; load() returns the agent list."""

        def loop():
            while True:
                time.sleep(interval_s)
                try:
                    self.reap_idle(load())
                except Exception as e:
                    log("idle", "FAILED", str(e))

        self._reaper = threading.Thread(target=loop, name="idle-reaper", daemon=True)
        self._reaper.start()

    def stop_all(self) -> None:
        for aid in list(self.running.keys()):
            try:
                self.stop(aid)
            except Exception as e:
                log("vm", "FAILED", "stop %s %s" % (aid, e))


def _setup_tap(slot: int) -> tuple[str, str, str, str]:
    name = "tapsbx%s" % slot
    net = 10 + slot
    host_ip = "172.16.%s.1" % net
    guest_ip = "172.16.%s.2" % net
    subnet = "172.16.%s.0/24" % net
    subprocess.call(["ip", "link", "del", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.check_call(["ip", "tuntap", "add", name, "mode", "tap"])
    subprocess.check_call(["ip", "addr", "add", host_ip + "/24", "dev", name])
    subprocess.check_call(["ip", "link", "set", name, "up"])
    subprocess.call(["sysctl", "-w", "net.ipv4.ip_forward=1"], stdout=subprocess.DEVNULL)
    _ipt(["-t", "nat", "-C", "POSTROUTING", "-s", subnet, "!", "-o", name, "-j", "MASQUERADE"]) or _ipt(
        ["-t", "nat", "-A", "POSTROUTING", "-s", subnet, "!", "-o", name, "-j", "MASQUERADE"]
    )
    # Internet out, not VM-to-VM. Established replies back in.
    _ipt(["-C", "FORWARD", "-i", name, "!", "-o", "tapsbx+", "-j", "ACCEPT"]) or _ipt(
        ["-A", "FORWARD", "-i", name, "!", "-o", "tapsbx+", "-j", "ACCEPT"]
    )
    _ipt(["-C", "FORWARD", "-o", name, "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT"]) or _ipt(
        ["-A", "FORWARD", "-o", name, "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT"]
    )
    _ipt(["-C", "FORWARD", "-i", "tapsbx+", "-o", "tapsbx+", "-j", "DROP"]) or _ipt(
        ["-I", "FORWARD", "-i", "tapsbx+", "-o", "tapsbx+", "-j", "DROP"]
    )
    # Guests must not open new connections to the WSL host.
    _ipt(["-C", "INPUT", "-i", name, "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT"]) or _ipt(
        ["-A", "INPUT", "-i", name, "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT"]
    )
    _ipt(["-C", "INPUT", "-i", name, "-j", "DROP"]) or _ipt(["-A", "INPUT", "-i", name, "-j", "DROP"])
    log("tap", "DONE", "%s %s" % (name, host_ip))
    return name, host_ip, guest_ip, host_ip


def _teardown_tap(name: str, slot: int) -> None:
    net = 10 + slot
    subnet = "172.16.%s.0/24" % net
    _ipt(["-t", "nat", "-D", "POSTROUTING", "-s", subnet, "!", "-o", name, "-j", "MASQUERADE"])
    _ipt(["-D", "FORWARD", "-i", name, "!", "-o", "tapsbx+", "-j", "ACCEPT"])
    _ipt(["-D", "FORWARD", "-o", name, "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT"])
    _ipt(["-D", "INPUT", "-i", name, "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT"])
    _ipt(["-D", "INPUT", "-i", name, "-j", "DROP"])
    subprocess.call(["ip", "link", "del", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    links = subprocess.check_output(["ip", "-br", "link"], text=True, stderr=subprocess.DEVNULL)
    if "tapsbx" not in links:
        _ipt(["-D", "FORWARD", "-i", "tapsbx+", "-o", "tapsbx+", "-j", "DROP"])


def _ipt(args: list[str]) -> bool:
    r = subprocess.call(["iptables"] + args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return r == 0


def _vnc_forward_loop(rt: Runtime) -> None:
    ls = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        ls.bind(("127.0.0.1", rt.vnc_port))
        ls.listen(8)
        ls.settimeout(0.5)
    except OSError as e:
        log("vnc", "FAILED", "bind 127.0.0.1:%s %s" % (rt.vnc_port, e))
        return
    log("vnc", "DONE", "127.0.0.1:%s" % rt.vnc_port)
    while not rt.stop_event.is_set():
        try:
            conn, _addr = ls.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        threading.Thread(target=_vnc_one, args=(rt, conn), daemon=True).start()
    try:
        ls.close()
    except OSError:
        pass


def _vnc_one(rt: Runtime, conn: socket.socket) -> None:
    try:
        vs, leftover = connect_vsock(rt.vsock, 5900, timeout=5.0)
        if leftover:
            conn.sendall(leftover)
        def a2b(src, dst):
            try:
                while True:
                    d = src.recv(65536)
                    if not d:
                        break
                    dst.sendall(d)
            except OSError:
                pass
        t = threading.Thread(target=a2b, args=(vs, conn), daemon=True)
        t.start()
        a2b(conn, vs)
    except Exception as e:
        log("vnc", "FAILED", str(e))
    finally:
        try:
            conn.close()
        except OSError:
            pass
