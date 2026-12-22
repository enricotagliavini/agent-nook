---
name: agent-nook
description: "Run commands in an isolated bubblewrap (bwrap) sandbox: control filesystem access with bind mounts, drop Linux capabilities, unshare namespaces (pid/uts/ipc/cgroup/user/network), pass secrets via /run/secrets, and optionally root the sandbox on an OCI image. Use when the user asks to sandbox or isolate an agent or command, restrict file or network access, run untrusted code, or configure ~/.config/agent-nook/sandbox.yaml. Requires a terminal with the agent-nook CLI and bwrap installed."
---

# Agent Nook — sandbox for AI agents

Generated with `agent-nook v{{VERSION}}`. This skill teaches you how to use and configure **agent-nook**, a lightweight sandbox for AI agents built on [bubblewrap (bwrap)](https://github.com/containers/bubblewrap) — the same isolation technology behind Flatpak. It runs unprivileged (no root, no daemon, no container runtime): the sandbox starts from the host filesystem by default, or from any standard OCI image.

## When to use agent-nook

- You need to run a command or agent **isolated from the host filesystem**: only explicitly mounted paths are visible.
- You want to **restrict what an agent can touch** (read-only project mounts, private tmpfs home, no network) without containers.
- You need to **pass secrets** (tokens, keys) into a command without exposing them on the command line, in `ps`, or in logs.
- You want a **reproducible root** from an OCI image (`docker://`, `oci:`, `file:`) with a writable overlay on top.

Do **not** use it as a bulletproof security boundary against a malicious program — it assumes the sandboxed software is trusted and may make mistakes. It is a DAC-style control over what an agent can access.

## Check the install

```bash
agent-nook --version        # CLI present?
bwrap --version             # bubblewrap present? (required)
skopeo --version            # only needed for OCI-image roots (optional)
```

If `bwrap` is missing: `dnf install bubblewrap`, `apt install bubblewrap`, or `pip install bubblewrap-bin`.
If `skopeo` is missing and you need OCI images: `dnf install skopeo` or `apt install skopeo`.
If `agent-nook` is missing: `pip install agent-nook` or `pipx install agent-nook`.

## Check the environment before you start

agent-nook runs unprivileged, so **which options you can use depends on the identity and capabilities the current environment gives you**, not on what agent-nook supports. Check before choosing `--uid` / `--gid` / `--cap-add`, or before writing them into `sandbox.yaml`.

### What to check

```bash
# 1. Who am I?
id -u; id -g

# 2. Which capabilities do I hold? (hex masks: Permitted, Effective, Bounding, Ambient)
grep ^Cap /proc/self/status
# Decode the Effective mask (CapEff) into capability names:
capsh --decode=$(awk '/^CapEff/{print $2}' /proc/self/status)   # needs libcap: dnf install libcap / apt install libcap2-bin

# 3. Are user namespaces usable at all? (agent-nook unshares one by default)
unshare --user --map-root-user true && echo "userns OK"
```

Two rules when reading the output:

- **A capability you do not hold cannot be granted.** `--cap-add CAP_X` only works if `CAP_X` is in the *bounding* set (`CapBnd`); otherwise bwrap silently cannot grant it.
- **agent-nook drops ALL capabilities by default.** Everything below must be added explicitly (`--cap-add CAP_X`, or `capabilities.keep` in the config).

### Scenario 1 — host root, run as the host user (the default)

`uid:` / `gid:` unset — the default for a `ro-bind / /` or `bind` root. The sandbox runs as *your* uid, bwrap forces a user namespace, and the uid map is `<uid> <uid> 1` (not uid 0). **No capabilities are needed.** This is the case that works everywhere, including inside another sandbox.

### Scenario 2 — host root, run as uid 0 (`--uid 0 --gid 0`)

The sandbox process is now root, and the kernel treats uid-0 mapping differently: mapping parent uid 0 into a new user namespace requires **CAP_SETFCAP**. The kernel snapshots that capability from the **parent** namespace at the instant the child namespace is created, so it must be granted to the **outer** sandbox — granting it only inside is too late.

| What you want to do inside the sandbox | Needs (granted to the **outer** sandbox) |
|---|---|
| Run another `bwrap` **with** a user namespace (agent-nook's default: `unshare.user: true`) | `CAP_SETFCAP` |
| Run another `bwrap` **without** a user namespace (`unshare.user: false`; privileged path, direct `clone(CLONE_NEWNS)`) | `CAP_SYS_ADMIN` |

`CAP_SETUID` / `CAP_SETGID` are **not** enough: the kernel checks the uid-0 mapping first and rejects before it ever looks at them.

```bash
# fails: bwrap: setting up uid map: Operation not permitted
agent-nook run --uid 0 --gid 0 bwrap --unshare-all --bind / / echo nested-root

# works
agent-nook run --uid 0 --gid 0 --cap-add CAP_SETFCAP bwrap --unshare-all --bind / / echo nested-root
```

### Scenario 3 — OCI image root

An image that declares no `USER` runs as **root (0:0)**, so this is the common case rather than an exception. Root inside the image still cannot write to paths that are read-only for everyone — `/usr/bin`, for example, is `0555` (`dr-xr-xr-x`) — so package installs fail:

```bash
# fails: Permission denied writing into /usr/bin
agent-nook run --oci-image docker://fedora:latest dnf install -y git

# works
agent-nook run --oci-image docker://fedora:latest --cap-add CAP_DAC_OVERRIDE dnf install -y git
```

`CAP_DAC_OVERRIDE` bypasses the file permission checks, which is what lets `dnf`/`rpm` write into those directories. It is **not** needed for a host/bind root, where the sandbox runs as the host user and `uid:`/`gid:` are unset.

### Reading bwrap errors back to a missing capability

| Error | Cause |
|---|---|
| `bwrap: setting up uid map: Operation not permitted` | uid 0 mapped into a new user namespace without `CAP_SETFCAP` on the outer sandbox |
| `bwrap: Creating new namespace failed: Operation not permitted` | namespace creation denied — no `CAP_SYS_ADMIN` (privileged path), or user namespaces disabled on the host |
| `Permission denied` while writing inside an OCI root | no `CAP_DAC_OVERRIDE` |

### Nesting sandboxes

Running a sandbox inside a sandbox is possible but **not** the default and not a typical use case: an OCI-rooted sandbox is already a throwaway root where you are root, so there is usually nothing to nest. If you do need it, grant the capability to the *outer* sandbox (Scenario 2) — like podman, nesting requires opting in.

## Quick start

```bash
# Run a command in a sandbox (config is auto-created on first run)
agent-nook run echo hello from sandbox

# Bind-mount a host directory into the sandbox
agent-nook run --bind ~/project:/workspace python3 script.py

# Read-only mount
agent-nook run --ro-bind ~/config:/config python3 script.py

# Full isolation: no network, private tmpfs home
agent-nook run --unshare network --bind ~/project:/workspace python3 script.py
```

On first run, agent-nook creates:

- `~/.config/agent-nook/sandbox.yaml` — the sandbox configuration (copied from the bundled default)
- `~/.local/state/agent-nook/` — log files (`agent-nook logs` reads them)
- `~/.cache/agent-nook/` — OCI image cache (only used with OCI-image roots)

All paths follow the XDG base directory spec (`XDG_CONFIG_HOME`, `XDG_STATE_HOME`, `XDG_CACHE_HOME`, `XDG_RUNTIME_DIR` are honored).

## How the sandbox works

The default config (`~/.config/agent-nook/sandbox.yaml`) ro-binds the host root (`/`), mounts `proc`/`dev`, gives the sandbox private tmpfs `/home`, `/tmp`, `/var/tmp`, `/run`, drops **all** Linux capabilities, and unshares the `pid`, `uts`, `ipc`, `cgroup` and `user` namespaces. **Network is NOT unshared by default** — add `unshare: network: true` (or `--unshare network`) to isolate the network stack.

Key rules:

- **At least one mount is required.** A config with zero mounts is rejected (the root would be empty).
- **Mounts are applied in topological order** (parents before children), irrespective of config order.
- **Capabilities**: `drop: ["ALL"]` by default; keep only what you need (`keep: ["CAP_NET_BIND_SERVICE"]`, full `CAP_` names).
- **Namespaces**: `pid`, `uts`, `ipc`, `cgroup`, `user`, `network` can be unshared. `network` implies `uts` + `ipc`.
- **Session safety**: `--new-session` (anti-TIOCSTI) and `--die-with-parent` are on by default.
- **OCI roots**: an `oci` mount (or `--oci-image`) is the whole sandbox root; it wins over any config `/` mount. There is only one root.

### Mount types

| Type | Purpose |
|------|---------|
| `bind` / `ro-bind` | Read-write / read-only host path |
| `bind-try` / `ro-bind-try` | Like bind, but skipped if the host source does not exist |
| `dev-bind` / `dev-bind-try` | Device bind mount |
| `tmpfs` | Private in-memory filesystem (`size: "100M"` optional) |
| `proc` / `dev` | Proc / dev filesystem |
| `dir` | Empty directory |
| `overlay` | Writable overlayfs union (writes persist to `source`) |
| `ro-overlay` | Read-only overlayfs union (≥2 `overlay-src` layers) |
| `tmp-overlay` | Overlayfs union with non-persistent (tmpfs) writes |
| `oci` | OCI image as read-only root with a writable overlay on top |

Bind-family mounts also accept `create-source: true` (+ `create-as: dir|file`) to create a missing host source before the sandbox starts.

## Configuration

Edit `~/.config/agent-nook/sandbox.yaml`. Top-level keys:

```yaml
name: agent-sandbox          # identifier, used in logs
chdir: /workspace            # working directory inside the sandbox
mounts:                      # REQUIRED, at least one entry
  - source: ~/project
    target: /workspace
    type: bind
capabilities:
  drop: ["ALL"]
  keep: []                   # e.g. ["CAP_NET_BIND_SERVICE"]
unshare:
  pid: true
  uts: true
  ipc: true
  cgroup: true
  user: true
  network: false             # true = isolate the network stack
hostname: agent-sandbox
die_with_parent: true
new_session: true
# uid: 1000                  # run as this uid (requires unshare.user)
# gid: 1000
# timeout: 60                # seconds; null/omitted = no timeout
# env_vars:                  # set env vars (supports ${VAR} and ${VAR:-default})
#   HOME: "${HOME}"
# unset_vars: ALL            # or a space-separated list of names
# secrets: []                # see below
# orchestration: []          # host-side helper processes, see below
```

Every option can be overridden at runtime with `run` flags (see the Commands section below). `${VAR}` / `${VAR:-default}` expansion works in config values.

### Secrets

Secrets are materialized on the host to a private `0600` temp file, read-only bind-mounted at `/run/secrets/<name>` inside the sandbox, and removed on teardown. The value never appears on a command line, in `ps`, or in logs.

```yaml
secrets:
  - name: gh-token           # -> /run/secrets/gh-token
    command: "gh auth token" # host command; stdout = secret value (no shell)
    env: GH_TOKEN            # optional: also export as this env var inside
  - name: ssh-key
    file: ~/.ssh/id_ed25519  # host file contents = secret value
```

Exactly one of `file` / `command` per entry. CLI equivalents: `--secret "gh-token=cmd:gh auth token"` (quote the whole value) and `--secret-env gh-token=GH_TOKEN` (opt-in env export; the name must match a declared `--secret`).

### Orchestration (host-side helpers)

`orchestration:` declares commands agent-nook starts on the **host** before the sandbox and stops after it exits — typically a stdio→socket bridge for an MCP server:

```yaml
orchestration:
  - command: "stdio-bridge --listen ${STDIO_SOCKET_PATH} -- node /opt/mcp/index.js"
    track-socket: true       # generate a unique socket name at run time
```

With `track-socket: true`, `${STDIO_SOCKET_PATH}` (full path), `${STDIO_SOCKET_NAME}` (basename) and `${STDIO_SOCKET_DIR}` (directory) are substituted into the command; the sandbox gets the same path as the `STDIO_SOCKET_PATH` env var plus a bind-mount at `/run/<name>`. The bundled `stdio_stub.py` is auto-mounted at `/run/stdio_stub.py` inside the sandbox (`agent-nook run python3 /run/stdio_stub.py`). Per-entry `wait-timeout` (default 30 s) and `keep` (default false) are supported.

### OCI images

```bash
# Pull into the shared cache (policies: never | newer | always)
agent-nook image pull docker://alpine:3.19
agent-nook image pull docker://ghcr.io/foo/agent:latest --name myagent

# Use it as the sandbox root (materialized read-only + writable overlay)
agent-nook run --oci-image myagent sh
agent-nook run --oci-image docker://ubuntu:24.04 python3 agent.py

# Manage the cache
agent-nook image list
agent-nook image rm myagent
```

In config, an `oci` mount supports `image` (required), `pull` (`never` default / `newer`), `persist` (default true), `reset` (default true — wipe the overlay each run; set false to carry it over for long activities, paired with `pull: never`), `platform` (e.g. `linux/amd64`) and optional `name` (cache folder). The image is fetched by **skopeo** and cached under `~/.cache/agent-nook/oci/`. Inside an OCI-rooted sandbox, `PATH` follows the image's own layout (an explicit `--env PATH=...` still wins), and the sandbox runs as the image's declared `USER` (root when none) — see [Scenario 3](#scenario-3--oci-image-root) for the capability that root then needs.

## Recipes

```bash
# Isolate an agent to its project directory only (private tmpfs home)
agent-nook run --bind ~/myproject:/workspace --chdir /workspace python3 agent.py

# No network access
agent-nook run --unshare network python3 script.py

# Read-only host data + writable scratch (overlay: writes go to ~/scratch-upper)
agent-nook run --overlay-src ~/data --overlay ~/scratch-upper:~/scratch-work:/scratch python3 analyze.py

# Reproducible root from an OCI image, fresh every run
agent-nook run --oci-image docker://python:3.12-slim python3 train.py

# Pass a token safely (file-only, at /run/secrets/api-token)
agent-nook run --secret api-token=/home/me/.config/token python3 deploy.py

# Pass a token and export it as an env var
agent-nook run --secret "api-token=cmd:pass show api" --secret-env api-token=API_TOKEN python3 deploy.py

# Bound the execution time
agent-nook run --timeout 120 python3 long_job.py

# Inspect what happened
agent-nook status
agent-nook logs -n 100
agent-nook logs -f          # follow live
```

## Commands

{{COMMANDS}}

## Keeping this skill up to date

The command reference above is generated from the installed CLI, so it can go stale when agent-nook is upgraded. Refresh it with:

```bash
agent-nook skills update        # project installs
agent-nook skills update -g     # global installs
```

`agent-nook skills list` shows where the skill is installed and whether it is current. For the full documentation (config reference, orchestration details, troubleshooting), see the project README: https://github.com/enricotagliavini/agent-nook