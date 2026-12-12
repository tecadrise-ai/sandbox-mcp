<div align="center">

# sandbox-mcp

**One isolated microVM per AI agent: a desktop, a browser and a private workspace, served over MCP.**

![Python](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![MCP](https://img.shields.io/badge/MCP-Streamable%20HTTP-6E56CF)
![Cloud Hypervisor](https://img.shields.io/badge/VM-Cloud%20Hypervisor-0B7285)
![KVM](https://img.shields.io/badge/requires-Linux%20%2B%20KVM-FCC624?logo=linux&logoColor=black)
![Tests](https://img.shields.io/badge/tests-62%20passing-2EA043)
![License](https://img.shields.io/badge/license-MIT-blue)

</div>

---

## Table of contents

- [Overview](#overview)
- [Why Cloud Hypervisor](#why-cloud-hypervisor)
- [Features](#features)
- [Architecture](#architecture)
- [Security model](#security-model)
- [Tech stack](#tech-stack)
- [Install](#install)
- [Guest image](#guest-image)
- [Configuration](#configuration)
- [Usage](#usage)
- [MCP tools](#mcp-tools)
- [Project structure](#project-structure)
- [Testing](#testing)
- [Roadmap](#roadmap)
- [License](#license)

## Overview

AI agents that run shell commands and drive a browser should not do it on your own machine. **sandbox-mcp** is a small standalone service that gives every agent its own [Cloud Hypervisor](https://www.cloudhypervisor.org/) virtual machine, with a lightweight desktop, Chromium, and the agent's working folder mounted at `/workspace`.

Agents talk to it through the [Model Context Protocol](https://modelcontextprotocol.io/) (MCP) over Streamable HTTP, encrypted with TLS by default. Each request carries a bearer token, and the token alone decides which agent, and therefore which VM, it belongs to. Tools never accept an agent id, so one agent cannot address another agent's sandbox.

| Problem | How sandbox-mcp handles it |
| --- | --- |
| Agent commands run with your user's rights | Commands run as an unprivileged user inside a KVM microVM |
| Agents can see each other's files | Each VM only mounts its own workspace through virtio-fs |
| A busy agent blocks the others | Blocking VM calls run off the event loop, so agents stay independent |
| Network access is all or nothing at host level | Network is a per-agent switch; with it off the VM has no NIC at all |
| Hard to see what an agent did | Every tool call is written to a timestamped audit log |

## Why Cloud Hypervisor

An agent that runs arbitrary shell commands and browses arbitrary websites is untrusted code. The isolation boundary has to hold even if that code finds a kernel bug.

- **Separate kernel per agent.** A Docker container shares the host's Linux kernel, so one kernel exploit inside a container can reach the host and every other agent. Each Cloud Hypervisor VM boots its own kernel behind KVM hardware virtualization, so an escape has to break the hypervisor, not just the kernel.
- **Small, memory-safe hypervisor.** Cloud Hypervisor is written in Rust and only emulates modern virtio devices, with no legacy hardware. That is a much smaller attack surface than a general-purpose emulator like QEMU.
- **Workspace mounting with virtio-fs.** The agent's real folder on the host appears inside the VM at `/workspace`, with no copying or syncing. Firecracker, the other popular microVM, does not support virtio-fs, so it can't mount a live host folder this way.
- **Control without a network.** virtio-vsock gives the host a private channel into the guest. That is why networking can be switched off completely and the tools still work.
- **Fast enough for a desktop.** Each VM runs a full guest with Chromium and a VNC desktop, and still boots to a ready helper in a few seconds.
- **Hard resource limits.** vCPU and RAM are fixed per VM by the hypervisor, so one runaway agent can't starve the others.
- **Open source and proven.** It's a Linux Foundation project and one of the hypervisors behind Kata Containers.

<img src="docs/hypervisor-comparison.svg" alt="Comparison of Docker container, Firecracker, QEMU and Cloud Hypervisor: own kernel per agent, hypervisor attack surface, live host folder mount (virtio-fs), and host control channel with network off. Cloud Hypervisor: own kernel yes, small attack surface, virtio-fs yes, vsock yes." width="870">

## Features

- **One VM per agent** using Cloud Hypervisor, booted on demand and idempotent on restart
- **Desktop and browser** in every VM: Chromium driven through Playwright over CDP, plus a VNC view bound to `127.0.0.1` only
- **Workspace mount**: the agent's folder appears at `/workspace` through virtio-fs, with optional **read-only mode** (`workspace_ro` / `read_only`) enforced at the host mount, guest mount, and `write_file` tool guard
- **Host control over virtio-vsock**, so control keeps working when guest networking is off
- **Optional network** per agent: its own tap device and NAT, with VM-to-VM and VM-to-host traffic dropped
- **TLS by default**: a self-signed certificate is created on first start; clients pin it by its file or SHA-256 fingerprint, with no domain or CA needed
- **Token tenancy**: tokens are printed once at registration and only their sha256 is stored
- **Admin registration over MCP**: an app holding the admin key lists images, registers agents, issues new tokens, resets images and unregisters, with no hand-edited config
- **Idle stop**: each VM stops after its own idle timeout (default 15 minutes, `0` = never)
- **Limits**: max VMs, total RAM budget, per-agent vCPU and RAM, clamped exec timeouts, capped output sizes
- **Audit log** in `[YYYY-MM-DD HH:MM:SS.mmm | step | STATUS]:` format; file contents are logged by length only
- **Tests**: unit tests without VMs and named integration tests that boot real VMs

## Architecture

```mermaid
flowchart LR
    A1[Agent A<br/>MCP client] -- "HTTPS + Bearer token A" --> S
    A2[Agent B<br/>MCP client] -- "HTTPS + Bearer token B" --> S
    S["sandbox-mcp<br/>(127.0.0.1, MCP server)"] --> R[(agents.toml<br/>token sha256 to agent)]
    S --> L[[audit log]]
    S -- "spawn / stop" --> VA
    S -- "spawn / stop" --> VB
    subgraph VA[VM for agent A]
        GA[sbx-agent.py<br/>vsock 5000] --- CA[Chromium + desktop]
        WA[/workspace/]
    end
    subgraph VB[VM for agent B]
        GB[sbx-agent.py<br/>vsock 5000] --- CB[Chromium + desktop]
        WB[/workspace/]
    end
    FA[(agent A folder)] -. virtio-fs .-> WA
    FB[(agent B folder)] -. virtio-fs .-> WB
```

How one tool call flows:

```mermaid
sequenceDiagram
    participant C as MCP client
    participant S as sandbox-mcp
    participant V as Cloud Hypervisor VM
    participant G as sbx-agent.py (guest)
    C->>S: exec {cmd} + Bearer token
    S->>S: sha256(token) to agent id, check limits
    S->>V: CONNECT 5000 over vsock socket
    V->>G: JSON line {op: exec, cmd}
    G->>G: run as user "agent" in /workspace, with timeout
    G-->>S: {exit_code, stdout, stderr}
    S->>S: write audit line
    S-->>C: tool result
```

Inside the guest, `sbx-agent.py` listens on vsock port 5000 and handles `exec`, `read_file`, `write_file` and `browser` requests. VNC is spliced from a host port on `127.0.0.1` to vsock port 5900.

## Security model

```mermaid
flowchart TB
    V1[VM 1] --- T1
    V2[VM 2] --- T2
    subgraph Host
        T1[tap for VM 1]
        T2[tap for VM 2]
        F{{"firewall: VM to VM dropped"}}
        N[NAT]
        S[sandbox-mcp]
    end
    T1 --> F
    T2 --> F
    F -- "only when network = true" --> N
    F -. "new connections dropped, replies allowed" .-x S
    N --> I((Internet))
```

- **Transport** is HTTPS by default. On first start the server creates a self-signed EC P-256 certificate in `tls/` next to the config (key mode `0600`). Clients pin that certificate, so tokens and tool traffic are encrypted and a man in the middle is rejected. `tls = "off"` is refused unless `listen_host` is loopback.
- **Tenancy** comes from the token, never from a tool argument. A client that sends an `agent_id` has it stripped.
- **Paths** are resolved inside `/workspace`; anything that escapes is rejected.
- **Network off** (the default) means the VM gets no network device, only vsock.
- **Network on** gives the VM its own tap and subnet. Traffic between VMs and new connections into the host are dropped; outbound traffic is NAT'ed.
- **VNC** listens on loopback only.
- **Admin key** is printed once and only its sha256 is stored (mode `0600`). Admin tools refuse agent tokens, and agent tools refuse the admin key.
- **Logs** never contain tokens or file contents.
- **Passing keys to a VM**: write them with `write_file` (for example to `/workspace/.sbx/keys.env`) and `source` that file inside the VM. The audit log records only the file's length. Never pass keys through `exec`, because the audit log records the full command.

Known limit: with network on, a VM can reach private addresses beyond the host, such as your LAN, through NAT. Blocking private ranges is on the roadmap.

## Tech stack

| Layer | Technology |
| --- | --- |
| Hypervisor | Cloud Hypervisor on KVM |
| Shared folders | virtiofsd (virtio-fs) |
| Host and guest control | virtio-vsock, JSON lines |
| MCP server | Python 3.12, `mcp` SDK 1.25 (Streamable HTTP), Starlette, Uvicorn |
| Guest image | Alpine Linux, Python 3, Node 22, Chromium, playwright-core |
| Networking | Linux tap devices, iptables NAT and drop rules |
| Tests | pytest, pytest-asyncio, httpx |

## Install

Requirements:

- Linux with KVM (tested on WSL2 Ubuntu with nested KVM)
- Root, for tap devices, iptables, and the first-time image and hypervisor install
- `curl`, `sha256sum`, `mkfs.ext4`, `mount`, `chroot`, `tar` on the host (normal on Ubuntu)

```sh
git clone https://github.com/tecadrise-ai/sandbox-mcp.git
cd sandbox-mcp

sudo bash fetch-hypervisor.sh   # Cloud Hypervisor, guest kernel, virtiofsd into /opt/sandbox-mcp/bin
sudo bash build-image.sh        # Alpine guest disk at /var/lib/sandbox-mcp/base/alpine.ext4
sudo bash run-sandbox-mcp.sh    # venv, config, admin key (printed once on first run), TLS fingerprint, restart the server
```

On the first run the script prints the admin key once; only its sha256 is stored in `/opt/sandbox-mcp/admin_key.sha256`. Apps use the admin key to list images and register agents (see [Registering agents](#registering-agents)). Lost it? `sudo PYTHONPATH=. /opt/sandbox-mcp/venv/bin/python -m sandbox_mcp.admin new-key` prints a new one and the old one stops working. Stop the server with `sudo bash stop-sandbox-mcp.sh`.

Runtime state lives in `/var/lib/sandbox-mcp` and `/run/sandbox-mcp`.

## Guest image

`build-image.sh` builds a 4G ext4 disk from the official Alpine 3.21 minirootfs (latest 3.21.x patch, checksum-verified). The guest gets bash, curl, git, Python 3, Node, Chromium, playwright-core 1.52.0, Xvfb, openbox, x11vnc, xdotool, user `agent` (uid 1000), and `/usr/local/bin/start-desktop.sh`.

Rebuild: `sudo FORCE=1 bash build-image.sh`. Write to another path with `OUT=`. Change the Alpine series with `ALPINE_VERSION=3.21`. Extra or fewer apk packages: set `PACKAGES` to a space-separated list before running the script.

Chromium keeps its profile in `/tmp` inside the VM, so cookies and logins reset on every VM start. Files in `/workspace` persist.

## Configuration

Copy `sandbox-mcp.example.toml` to `sandbox-mcp.toml` (git-ignored).

| Key | Meaning |
| --- | --- |
| `listen_host`, `listen_port` | Bind address; default `127.0.0.1`. Any other address needs TLS on |
| `tls` | `auto` (default): HTTPS with a self-signed certificate made on first start. `off`: plain HTTP, loopback only |
| `tls_hosts` | Extra host names or IPs clients use to reach the server; added to the certificate |
| `tls_dir` | Where `cert.pem` and `key.pem` live; default `tls/` next to the config |
| `max_vms`, `total_ram_mb` | Admission limits for all VMs together |
| `images_dir` | Per-agent sparse disk copies |
| `log_dir` | Audit logs, `audit-YYYY-MM-DD.log` |
| `base_image` | Default VM image. Every `*.ext4` file in the same folder is offered as an image choice |
| `workspaces_dir` | One folder per registered agent, mounted as `/workspace` in its VM; default `/var/lib/sandbox-mcp/workspaces` |
| `allowed_workspace_roots` | Parent folders whose subfolders an admin may mount as an agent's `/workspace`. Not set (default): the TecAdRiseBot `workspaces` folders found on Windows drives under `/mnt` (local WSL). `[]` turns custom workspaces off |
| `admin_key_path` | Where the admin key hash lives; default `admin_key.sha256` next to the config |
| `kernel`, `ch_bin`, `virtiofsd_bin` | Hypervisor paths |
| `exec_timeout_default_s`, `exec_timeout_max_s` | Exec time limits |
| `max_vcpu`, `max_ram_mb` | Upper limits for values set with `sandbox_config` (RAM is also capped by `total_ram_mb`) |

### Registering agents

An app that holds the admin key registers agents over MCP, so nobody edits `agents.toml` by hand:

1. `sandbox_images` lists the images in the base folder and the allowed ranges for vCPU, RAM and idle timeout.
2. `sandbox_register(agent, image, vcpu, ram_mb, network, idle_minutes, workspace, workspace_ro)` saves the agent, makes its workspace folder under `workspaces_dir` (or uses `workspace`, a host folder strictly inside `allowed_workspace_roots`, optionally read-only with `workspace_ro=true`), picks a free VNC port and returns the agent token once. Only the token's sha256 goes into `agents.toml`. Registering the same agent again fails with `already registered`.
3. The app connects with the agent token. On the first `sandbox_start` the agent's disk is copied from its image.

If the app loses the token, `sandbox_new_token(agent)` issues a new one; the disk, files and settings stay. Tokens cannot be recovered because only hashes are stored.

`sandbox_set_workspace(agent, workspace, read_only)` switches an agent between its default folder (`workspace=""`) and an allowed host folder, such as the app's own working folder for that agent, and toggles read-only mounting (`read_only=true`). A running VM is stopped so the next start mounts the new folder. The path must be an existing folder strictly inside one of the allowed roots, after symlinks are resolved.

Per-agent settings are `image`, `vcpu`, `ram_mb`, `network`, `idle_minutes` (stop the VM after that many minutes without tool calls, 0 = never), `workspace`, `workspace_ro` and `vnc_port`. An agent can change its own `vcpu`, `ram_mb`, `network` and `idle_minutes` with `sandbox_config`; no image rebuild is needed.

The CLI still works for scripts and tests:

```sh
sudo PYTHONPATH=. /opt/sandbox-mcp/venv/bin/python -m sandbox_mcp.register --agent-id demo --workspace /path/to/workspace
```

## Usage

Point any MCP client at `https://127.0.0.1:<listen_port>/mcp` with the header `Authorization: Bearer <token>`.

```json
{
  "mcpServers": {
    "sandbox": {
      "url": "https://127.0.0.1:8765/mcp",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```

The certificate is self-signed, so the client must trust it explicitly. Either use `tls/cert.pem` as the CA file, or compare the server certificate with the fingerprint printed at start and at register:

```sh
sudo PYTHONPATH=. /opt/sandbox-mcp/venv/bin/python -m sandbox_mcp.tls   # prints sha256:AB:CD:...
```

```python
import ssl, httpx
ctx = ssl.create_default_context(cafile="tls/cert.pem")
httpx.AsyncClient(verify=ctx, headers={"Authorization": "Bearer <token>"})
```

Never turn certificate checks off in the client. If the certificate is regenerated (for example after adding `tls_hosts`), clients must re-pin the new fingerprint.

A typical session: `sandbox_start`, then `exec`, `read_file`, `write_file` and the browser tools, then `sandbox_stop`.

The guest browser runs as uid 1000. If the host workspace is not writable by that user, `screenshot` still returns the PNG to the client but cannot save a copy under `/workspace/.sbx/screens`. Folders made by `sandbox_register` are owned by uid 1000. For folders passed to the CLI, register logs a warning and does not change permissions.

## MCP tools

| Tool | What it does |
| --- | --- |
| `sandbox_start` | Boot the VM (idempotent) and wait until the guest helper is ready |
| `sandbox_stop` | Stop the VM, virtiofsd, the VNC forwarder and the tap |
| `sandbox_status` | Running state, pid, uptime, vCPU, RAM, RSS, VNC address, network |
| `sandbox_config` | Read or change this agent's `vcpu`, `ram_mb`, `network` and `idle_minutes`, and show its image; saved to `agents.toml` and applied on the next `sandbox_start`. Returns `restart_needed` when the VM is running with old values |
| `exec` | Run a command as the unprivileged guest user in `/workspace` |
| `read_file`, `write_file` | Files relative to `/workspace` |
| `browser_open`, `browser_click`, `browser_type` | Drive Chromium through Playwright |
| `browser_snapshot` | URL, title and visible text (8 KB) |
| `screenshot` | PNG returned as an MCP image; a copy is saved under `/workspace/.sbx/screens/` when the workspace is writable by uid 1000 |

Output is capped at 64 KB per stream and 1 MB per file. Exec timeouts kill the whole process group.

Admin tools need the admin key as the Bearer token and refuse agent tokens; agent tools refuse the admin key.

| Admin tool | What it does |
| --- | --- |
| `sandbox_images` | Image names, the default image and allowed setting ranges |
| `sandbox_register` | Register an agent with image and settings; returns its token once |
| `sandbox_new_token` | Replace an agent's token; disk, files and settings stay |
| `sandbox_unregister` | Stop the VM, delete the agent's entry and VM disk; workspace files are kept |
| `sandbox_set_workspace` | Mount an allowed host folder (or the default folder) as the agent's `/workspace`, with optional `read_only=true`; stops a running VM |
| `sandbox_reset_image` | Stop the VM, delete its disk and switch to another image; installed software is lost, workspace files and the token stay |

## Project structure

```text
sandbox-mcp/
├── sandbox_mcp/
│   ├── server.py        # MCP server, auth middleware, tools
│   ├── vm.py            # VM lifecycle, virtiofsd, tap and iptables
│   ├── vsock.py         # host side of the vsock channel
│   ├── registry.py      # agents.toml, token hashing
│   ├── admin.py         # admin key and image list
│   ├── register.py      # register CLI
│   ├── config.py        # sandbox-mcp.toml loader
│   ├── tls.py           # self-signed certificate, fingerprint, bind check
│   ├── limits.py        # admission and timeout limits
│   ├── paths.py         # workspace path guard
│   ├── audit.py         # audit log
│   ├── logutil.py       # timestamped log lines
│   ├── inject.py        # copies guest helpers into the agent disk image
│   └── guest/
│       ├── init.sh          # guest init
│       ├── sbx-agent.py     # guest helper on vsock 5000
│       └── sbx-browser.js   # Playwright browser driver
├── tests/sandbox/       # unit and integration tests
├── build-image.sh          # Alpine guest disk from official minirootfs
├── fetch-hypervisor.sh     # Cloud Hypervisor, kernel, virtiofsd into /opt/sandbox-mcp/bin
├── run-sandbox-mcp.sh      # install and start
├── stop-sandbox-mcp.sh     # stop
├── run-tests.sh         # run the test suite (Linux)
├── run_all_tests.bat    # run the test suite through WSL (Windows)
├── sandbox-mcp.example.toml
└── requirements.txt
```

## Testing

```sh
sudo bash run-tests.sh          # Linux
run_all_tests.bat               # Windows, through WSL
```

- **TLS tests**: TLS on by default, certificate and private key created (key mode `0600`) and reused, SAN covers the requested hosts, fingerprint matches the file, `tls = "off"` only on loopback, unknown modes rejected, HTTPS works with the pinned certificate, an untrusting client is rejected, plain HTTP is refused, and the served certificate matches the fingerprint.
- **Config tests**: `sandbox_config` reads current settings, saves changes without touching the token or workspace, changes only the calling agent, rejects out-of-range values without saving, reports `restart_needed` only when the VM is running and something changed, and writes an audit line.
- **Admin tests**: admin key made once with only its hash stored (mode 600) and replaced by `new-key`, image list, admin tools refuse agent tokens and agent tools refuse the admin key, register saves all settings and a server-side workspace and returns a token that is not stored, duplicate and bad input rejected without saving, new token keeps disk and settings, unregister stops the VM and deletes entry and disk but keeps files, reset switches image, custom workspaces off with `[]` and limited to subfolders of the allowed roots, default roots found under `/mnt`, `idle_minutes` in `sandbox_config`, idle VMs stopped (busy ones and `0` never), audit lines without tokens.
- **Unit tests** (no VM): token mapping, unknown tokens, tool schemas without `agent_id`, path guards, timeout clamping, admission limits, failed tools raise `ToolError`, register warns when the workspace is not writable by uid 1000.
- **Shutdown tests**: SIGTERM runs the stop-all-VMs hook before the process exits, and a VM start clears a leftover hypervisor or virtiofsd process of the same agent but leaves unrelated processes alone.
- **Integration tests** (real VMs, over HTTPS with a pinned certificate): start and status, exec, files, cross-agent denial, exec timeout as an MCP tool error, concurrent agents not blocking each other, VM-to-VM and VM-to-host isolation with outbound NAT still working, browser open/snapshot/click/type, screenshot still returns an image when `/workspace/.sbx/screens` cannot be written, screenshot of a large canvas (PNG over 200 KB), snapshot of a page with more than 64 KB of text, failed browser calls set `isError`, VNC handshake, cleanup with no VMs, taps or firewall rules left behind, new `sandbox_config` values (vCPU, RAM) applied on the next start, and the admin flow over HTTPS (list images, register, start and use the VM with the new token, duplicate refused, tokens kept to their role, new token makes the old one 401, unregister deletes the disk and keeps files).

Test logs are written to `tests/sandbox/logs/`.

## Roadmap

- Block private address ranges when network is on
- Disk snapshots and restore
- Outbound domain allowlist
- Metrics endpoint
- VNC passwords

## License

[MIT](LICENSE)
