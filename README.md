# Agent Nook — Simple Agent Sandbox

A lightweight sandbox for AI agents using **[bubblewrap](https://github.com/containers/bubblewrap) (bwrap)** to isolate the agent from the host system.

> **Lightweight**. **Fast**. **No special privileges**. **Easy to install**.

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)
[![GitHub](https://img.shields.io/badge/github-agent--nook-blue)](https://github.com/enricotagliavini/agent-nook)

## What is this?

A simple sandbox for AI agents, built on top of **[bubblewrap](https://github.com/containers/bubblewrap)** — the low-level sandboxing tool at the core of [Flatpak](https://flatpak.org/).

Unlike full container systems (podman, docker, apptainer), this is:
- **Runs off the host filesystem by default** — zero setup, no image to download; the sandbox starts from the host OS
- **Or any standard OCI image** — root the sandbox on a `docker://`, `oci:`, or `file:` image (self-contained, reproducible root) with a writable overlay on top
- **No root required** — works with unprivileged users
- **Lightweight & fast** — minimal overhead, no daemon required
- **Easy to install** — python based, minimal dependencies (Python + PyYAML + zstandard), pip or pipx install
- **No online services interaction** — it doesn't need to download recipes or templates online. Should be simple enough to setup the configuration from the examples

This project has similarities and shares many goal with the following projects, which you can consider as alternative is you wish:
 - [Docker Sandboxes](https://www.docker.com/products/docker-sandboxes/)
 - [Nono](https://github.com/nolabs-ai/nono)
 - [Fence](https://github.com/fencesandbox/fence)
 - [Anthropics' sandbox-runtime](https://github.com/anthropics/sandbox-runtime)

While the main driver for writing this project is the sandboxing / isolation of AI agents, <ins>it can be used to sandobox pretty much anything</ins>.

## Why?

AI Agents usually run with the same UID / GID as your daily user. This means that discretionary access control (DAC) has no way to distinguish it from the human behind the screen. You might not want to share all of your data with the AI Agent, or let it change files in your home directory. As we all know sometimes AI makes mistakes, like in this case, which happened during the development of this very project:

<img width="1651" height="395" alt="Screenshot_20260908_131001" src="https://github.com/user-attachments/assets/c2c7fb5b-2afb-48ca-98fb-361e97ded752" />

the agent tried to `rm -rf ~/.config` that would have wiped a lot of important files in my personal home directory. Luckily opencode stopped the execution and asked as it detected this was not within the project directory. However, there are easy bypass for the AI agent, and I might not be so lucky next time. However, I still want to share data with the agent, for example the git repo itself so it can help me coding. This tool is meant to give you the possibility of decide how to isolate the agent and what to share with it. You can even force it to be unable to use the network, if you like. However, I would **discourage considering this tool a bulletproof security tool**. The main objective is to control what the AI agent can do / access, but it assume the agent itself is trust-able software, that might make, unintentional, mistakes.

## Important notes!

This is a project I do during my spare time. **It may contain errors or security bugs**, so use it at your own risk and don't run untrusted / malicious code within the sandbox. It might find a way out and eat your hamster.

## Special thanks

This project is being developed with the assistance of AI open weight models and a lot of free and open software. With all of the following (plus more) this would not have been possible. A big thank you to everybody!

 - [Qwen AI model](https://huggingface.co/Qwen) [Ornith AI](https://ornith.ai/) for providing the open weight models.
 - [Qwen-code](https://github.com/qwenLM/qwen-code) and [Oh My Pi](https://github.com/can1357/oh-my-pi) the AI coding agents I used for this project.
 - [Lemonade AI server](https://lemonade-server.ai/) for the easy to use personal and local AI server.
 - [AMD ROCm](https://github.com/ROCm) for the great Linux support. Using ROCm on Fedora worked out of the box and it was a trouble free experience.
 - [The Mesa 3D Graphics Library](https://mesa3d.org/) for the amazing work on the Vulkan backend.
 - [Fedora](https://fedoraproject.org/kde) [Plasma Desktop](https://kde.org/) edition, for making a great Linux distro and packaging ROCm and llama-cpp making it a trouble free installation experience.
 - [GNU](https://www.gnu.org/) for start and promoting important free software projects.
 - [Linux](https://www.kernel.org/) For providing the kernel to run all of this.

## Quick Start

```bash
git clone https://github.com/enricotagliavini/agent-nook
cd agent-nook
pip install -e .
agent-nook run echo hello from sandbox
```

## Design Decisions

| Concern | Choice | Why |
|---------|--------|-----|
| Sandboxing | Bubblewrap | Low-level, no root, no daemon, Flatpak-proven |
| Images | Optional | The sandbox roots on the host filesystem (no download) **or** on any standard OCI image (`docker://`, `oci:`, `file:`), materialized read-only under a writable overlay |
| Runtime | None | bwrap has no background service |
| Config format | YAML | Human-readable, standard for config files |
| Logging | `logging` module + XDG | Standard library, no dependencies |
| Language | Python 3.12+ | Type hints, dataclasses, modern features |

## How it works

```
Agent → bwrap sandbox → isolated filesystem + capabilities → agent runs safely
```

Bubblewrap applies filesystem isolation, network isolation, and capability restrictions in userspace — no privileged containers or root needed (it does unshare kernel namespaces).

### What bubblewrap does

Bubblewrap creates a **userspace sandbox** by:
1. **Filesystem isolation**: Mounts a temporary root filesystem and selectively overlays host directories via bind mounts
2. **Namespace isolation**: Separates processes into isolated PID, UTS, IPC, cgroup, user, and network namespaces
3. **Capability restrictions**: Drops dangerous Linux capabilities by default
4. **Session isolation**: Creates a new session (`--new-session`) to prevent TIOCSTI attacks
5. **Parent binding**: Ensures sandbox dies with parent (`--die-with-parent`)

### Mount types

Fourteen mount types are supported:

| Type | Syntax | Description |
|------|--------|-------------|
| `bind` | `--bind SRC DEST` | Read-write bind mount |
| `ro-bind` | `--ro-bind SRC DEST` | Read-only bind mount |
| `dev-bind` | `--dev-bind SRC DEST` | Device bind mount |
| `bind-try` | `--bind-try SRC DEST` | Like `bind`, but skipped if SRC does not exist |
| `ro-bind-try` | `--ro-bind-try SRC DEST` | Like `ro-bind`, but skipped if SRC does not exist |
| `dev-bind-try` | `--dev-bind-try SRC DEST` | Like `dev-bind`, but skipped if SRC does not exist |
| `tmpfs` | `--size SIZE --tmpfs TARGET` | Temporary filesystem in memory |
| `proc` | `--proc TARGET` | Proc filesystem |
| `dev` | `--dev TARGET` | Dev filesystem |
| `dir` | `--dir TARGET` | Directory without content check |
| `overlay` | `--overlay-src SRC… --overlay RWSRC WORKDIR DEST` | Writable overlayfs union; writes go to RWSRC |
| `ro-overlay` | `--overlay-src SRC… --ro-overlay TARGET` | Read-only overlayfs union (≥2 layers) |
| `tmp-overlay` | `--overlay-src SRC… --tmp-overlay TARGET` | Overlayfs union with non-persistent writes |
| `oci` | `--overlay-src MERGED --overlay UPPER WORK /` | OCI image as read-only root with a writable overlay on top |

### Namespace isolation

Six namespace types can be unshared (isolated):

| Namespace | Flag | Description |
|-----------|------|-------------|
| PID | `--unshare-pid` | Isolate process tree |
| UTS | `--unshare-uts` | Isolate hostname/domainname |
| IPC | `--unshare-ipc` | Isolate inter-process communication |
| cgroup | `--unshare-cgroup` | Isolate cgroup hierarchy |
| user | `--unshare-user` | Isolate user IDs |
| network | `--unshare-net` | Isolate network stack (also implies UTS and IPC) |

**Note:** Specifying `--unshare-net` automatically enables `--unshare-uts` and `--unshare-ipc`.

### Example bwrap command

```bash
bwrap \
  --die-with-parent \
  --new-session \
  --bind /host/data /sandbox/data \
  --ro-bind /host/config /sandbox/config \
  --cap-drop ALL --cap-add CAP_CHOWN CAP_DAC_OVERRIDE \
  --unshare-pid --unshare-uts --unshare-ipc --unshare-cgroup --unshare-user --unshare-net \
  --chdir /sandbox \
  python3 agent.py
```

### Mount ordering

Mounts are applied in **topological order** (parents before children). For example:

```yaml
mounts:
  - target: /home
    type: tmpfs
  - source: /home/user/project
    target: /home/project
    type: bind
```

The sandbox will correctly mount `/home` first, then `/home/project` as a subdirectory, **irrespective of the order** in which they are specified in the configuration file.

## Installation

It is recommended to use the bubblewrap version that comes from the OS. If you OS supports flatpak bubblewrap should be already installed. If there is bubblewrap available, install adding the optional `[bubblewrap]` dependencies to pull a binary build from PyPi.

### From source

```bash
git clone https://github.com/enricotagliavini/agent-nook
cd agent-nook
pip install -e ".[dev]"  # with dev dependencies
pip install -e ".[bubblewrap]"  # with bubblewrap dependency in case it's not already installed and available by the OS
```

### With pip

```bash
pip install agent-nook
agent-nook run echo hello
```

### With pipx

```bash
pipx install agent-nook
agent-nook run echo hello
```

## CLI Usage

### Available subcommands

| Command | Description |
|---------|-------------|
| `run` | Run a command in a sandbox |
| `status` | Show agent-nook status |
| `logs` | Show recent logs (live follow with `-f`) |
| `list` | List available sandboxes |
| `image` | Manage local OCI images (`image pull` / `image list` / `image rm`) |
| `skills` | Manage the AI agent skill (`skills preview` / `list` / `add` / `update` / `remove`) |

### Running a command in a sandbox

```bash
# Basic usage
agent-nook run python3 my_script.py

# With a Python inline script
agent-nook run python3 -c "print('hello')"

# With bind mounts
agent-nook run --bind /host/data:/sandbox/data python3 script.py

# Read-only bind mount
agent-nook run --ro-bind /host/config:/sandbox/config python3 script.py

# Bind mount that is skipped if the host source does not exist
agent-nook run --bind-try /host/data:/sandbox/data python3 script.py

# Read-only bind mount, skipped if the host source does not exist
agent-nook run --ro-bind-try /host/config:/sandbox/config python3 script.py

# Custom config file
agent-nook run --config /path/to/config.yaml python3 script.py

# Override capabilities
agent-nook run --cap-add NET_BIND_SERVICE --cap-add SYS_PTRACE python3 net_script.py

# Drop capabilities
agent-nook run --cap-drop SYS_ADMIN --cap-drop SYS_PTRACE python3 safe_script.py

# Unshare namespaces (comma-separated)
agent-nook run --unshare pid,uts,ipc python3 script.py

# Environment variables
agent-nook run --env PATH=/usr/bin --env HOME=/root python3 script.py

# Unset environment variables
agent-nook run --unset-env PATH --unset-env HOME python3 script.py

# Secrets: pass a host file's contents as a secret, mounted read-only at
# /run/secrets/<name> (never on the command line or in the logs)
agent-nook run --secret gh-token=/home/enrico/.config/gh/token python3 deploy.py

# Secrets: derive the value from a host command's stdout (no shell involved).
# Quote the whole NAME=cmd:ARGS so the words stay one --secret value:
agent-nook run --secret "gh-token=cmd:gh auth token" python3 deploy.py

# Secrets: also export the secret inside the sandbox as an env var (opt-in)
agent-nook run --secret "gh-token=cmd:gh auth token" --secret-env gh-token=GH_TOKEN python3 deploy.py

# Custom hostname
agent-nook run --hostname my-agent python3 script.py

# Override the timeout (seconds)
agent-nook run --timeout 60 python3 my_script.py

# Work in specific directory
agent-nook run --chdir /home/enrico python3 my_script.py

# Work directory from config
agent-nook run python3 my_script.py

# Quiet mode (suppress non-error output; global flag, before the subcommand)
agent-nook --quiet run python3 my_script.py
```

### Viewing logs

```bash
# Show the last 50 lines
agent-nook logs

# Show the last 100 lines
agent-nook logs -n 100

# Follow the log live (like `tail -F`); stop with Ctrl+C
agent-nook logs -f

# Follow, starting from the last 100 lines (`-F` / `--follow` work too)
agent-nook logs -F -n 100
```

### CLI Reference

| Flag | Description |
|------|-------------|
| `CMD [ARGS...]` | Command to execute in the sandbox (e.g. `python3 agent.py`) |
| `--config CONFIG` | Override config file path (default: `~/.config/agent-nook/sandbox.yaml`) |
| `--chdir DIR` | Change working directory in sandbox (overrides config) |
| `--cap-add CAP` | Add capability (e.g. `CAP_NET_BIND_SERVICE`, repeat for multiple) |
| `--cap-drop CAP` | Drop capability (e.g. `CAP_SYS_ADMIN`, repeat for multiple) |
| `--unshare NS` | Unshare namespace (e.g. `pid,uts,ipc`, repeat for multiple) |
| `--bind SRC:DEST` | Bind mount host SRC to sandbox DEST (repeat for multiple) |
| `--ro-bind SRC:DEST` | Read-only bind mount host SRC to sandbox DEST (repeat for multiple) |
| `--bind-try SRC:DEST` | Bind mount host SRC to sandbox DEST, skipped if SRC does not exist (repeat for multiple) |
| `--ro-bind-try SRC:DEST` | Read-only bind mount host SRC to sandbox DEST, skipped if SRC does not exist (repeat for multiple) |
| `--overlay SRC:WORKDIR:DEST` | Writable overlayfs mount: reads prefer SRC, then the preceding `--overlay-src` layers; writes go to SRC (repeat for multiple) |
| `--ro-overlay DEST` | Read-only overlayfs mount from at least two preceding `--overlay-src` layers (repeat for multiple) |
| `--tmp-overlay DEST` | Overlayfs mount from preceding `--overlay-src` layers with non-persistent writes (repeat for multiple) |
| `--overlay-src SRC` | Lower layer for the next `--overlay`/`--ro-overlay`/`--tmp-overlay` (repeat for multiple) |
| `--oci-image REF` | Run the sandbox with this OCI image as the root (`REF` is `docker://`, `oci:`, or `file:`); materialized as a read-only root with a writable overlay on top (set `platform`/`persist`/`reset` in the config file). If `REF` matches the name of a previously pulled image, that image is reused. Wins over any "/" mount in the config file; there is only one root. |
| `--pull POLICY` | Pull policy for oci mounts: `never` (use cache only) or `newer` (auto-pull when the image digest changed; overrides config). To manage the image store itself (pull ahead of time under a name, list, or remove), use the `image` subcommand (see [Image management](#image-management)) |
| `--env KEY=VALUE` | Set environment variable (repeat for multiple) |
| `--unset-env KEY` | Unset environment variable (repeat for multiple) |
| `--secret NAME=SOURCE` | Add a secret from a host file (`NAME=/path`) or a host command (`NAME=cmd:ARGS`); the command's stdout becomes the secret value (a single trailing newline is stripped). Read-only bind-mounted at `/run/secrets/<name>` (repeat for multiple) |
| `--secret-env NAME=VAR` | Export a `--secret` inside the sandbox as the env var `VAR` (opt-in; without it the secret is file-only) (repeat for multiple) |
| `--hostname HOSTNAME` | Set sandbox hostname |
| `--uid UID` | Run the sandbox as this uid instead of the host user (defaults to the image's declared USER for OCI image roots; requires `--unshare-user`) |
| `--gid GID` | Run the sandbox as this gid instead of the host group (defaults to the image's declared GROUP for OCI image roots; requires `--unshare-user`) |
| `--timeout SECONDS` | Maximum execution time in seconds (overrides config) |
| `--new-session` | Create new session (prevents TIOCSTI attacks, **default: on**) |
| `--no-new-session` | Don't create new session (allows TIOCSTI) |
| `--version` | Print version and exit |
| `-v`/`--verbose` | Enable verbose output |
| `-q`/`--quiet` | Suppress non-error output (log level WARN) |
| `--die-with-parent` | Kill sandbox child when parent dies (**default: on**) |
| `--no-die-with-parent` | Keep sandbox alive after parent exits |

Console log lines carry a `YYYY-MM-DD HH:MM:SS - agent_nook[<sandbox>] - <LEVEL> - ` prefix only for `WARNING` and above. `INFO`/`DEBUG` print as a clean, unprefixed message (e.g. `No images cached.`), so routine output stays readable while problems still stand out. The on-disk log file keeps the full prefix on every line. `-q`/`--verbose` still only change the level threshold.

## Configuration

Configuration follows [XDG Base Directory Specification](https://specifications.freedesktop.org/basedir-spec/basedir-spec-latest.html).

### Where config lives

- `~/.config/agent-nook/sandbox.yaml` — Main sandbox configuration
- `~/.local/state/agent-nook/` — Log files; lines are tagged with the active sandbox name (e.g., `agent_nook[mybox]`)

### Setting up config

To create or edit the configuration, edit `~/.config/agent-nook/sandbox.yaml` directly.

The config uses YAML format with these top-level keys:

```yaml
name: agent-sandbox
chdir: /home/enrico
mounts:
  - source: /home/enrico/project
    target: /workspace
    type: bind
capabilities:
  drop: ["ALL"]
  keep: ["CAP_CHOWN", "CAP_DAC_OVERRIDE"]
unshare:
  pid: true
  ipc: true
  uts: false
  user: true
```

You can override any config option at runtime via CLI flags:

```bash
agent-nook run --chdir /tmp --cap-add NET_BIND_SERVICE python3 agent.py
```

### Default sandbox config

See [sandbox.yaml](src/agent_nook/config/sandbox.yaml)

### Customizing config

Edit `~/.config/agent-nook/sandbox.yaml` to customize:

- **`name`**: Sandbox identifier (used in logs)
- **`chdir`**: Working directory inside the sandbox
- **`mounts`**: Mounts from host to sandbox. **At least one mount is required** — a config with no mounts is rejected, because the sandbox root would be completely empty (you can also add one at runtime via `--bind`). See below for supported types.
- **`capabilities`**: Linux capabilities to drop (`drop: ["ALL"]`) or keep (`keep: ["CAP_CHOWN"]`)
- **`unshare`**: Which namespaces to unshare (isolate) — `pid`, `uts`, `ipc`, `cgroup`, `user`, `network`
- **`hostname`**: Sandbox hostname (implies UTS namespace unshare)
- **`die_with_parent`**: Kill sandbox children when parent exits (default: `true`). Relies on the kernel's `PDEATHSIG` (bwrap's `--die-with-parent`); on systems where that mechanism is restricted or ignored (some containerized/CI environments), sandboxed processes may outlive agent-nook.
- **`new_session`**: Create a new session (prevents TIOCSTI attacks, default: `true`)
- **`uid`**: Run the sandbox as this uid instead of the host user. Default: unset = host user for a host/bind root; the image's declared USER for an OCI image root (the loader substitutes a sentinel the builder resolves to the image's own user, or root, `0:0`, when the image declares none). Requires the `user` namespace in `unshare` (enabled by default). Can be overridden at runtime with `--uid UID`.
- **`gid`**: Run the sandbox as this gid instead of the host group. Default: unset = host group for a host/bind root; the image's declared group for an OCI image root (root, `0:0`, when the image declares none). Requires the `user` namespace in `unshare` (enabled by default). Can be overridden at runtime with `--gid GID`.
- **`timeout`**: Maximum execution time in seconds (`null` = no timeout). Can be overridden at runtime with `--timeout SECONDS`. On timeout, agent-nook exits non-zero and kills the bwrap process; the sandboxed command itself is terminated via `die_with_parent`, so it carries the same platform caveat — on systems that ignore `PDEATHSIG`, the command may keep running until it finishes on its own.
- **`env_vars`**: Environment variables to set (YAML map: `KEY: value`)
- **`unset_vars`**: Environment variables to unset as a space-separated string, or `ALL` to clear all env vars (e.g. `unset_vars: "PATH HOME"` or `unset_vars: ALL`)
- **`orchestration`**: Host-side commands to start before the sandbox (e.g. a stdio→socket bridge) and stop after it exits — see [Orchestration](#orchestration)

### Supported mount types

Fourteen mount types are supported:

```yaml
# Read-write bind mount
mounts:
  - source: /host/path
    target: /sandbox/path
    type: bind

# Read-only bind mount
  - source: /host/config
    target: /sandbox/config
    type: ro-bind

# Device bind mount
  - source: /dev/sda
    target: /sandbox/dev
    type: dev-bind

# Bind mount skipped if the source does not exist (like `bind`, but never fails)
  - source: /host/path
    target: /sandbox/path
    type: bind-try

# Read-only bind mount, skipped if the source does not exist
  - source: /host/config
    target: /sandbox/config
    type: ro-bind-try

# Device bind mount, skipped if the source does not exist
  - source: /dev/sda
    target: /sandbox/dev
    type: dev-bind-try

# Temporary filesystem (in memory)
  - target: /tmp
    type: tmpfs

# with optional size
  - target: /sandbox/cache
    type: tmpfs
    size: "100M"

# Proc filesystem
  - target: /sandbox/proc
    type: proc

# Dev filesystem
  - target: /sandbox/dev
    type: dev

# Directory without content check
  - target: /sandbox/workspace
    type: dir

# Writable overlayfs union (writes go to `source` and persist on the host)
  - source: /host/upper
    workdir: /host/upper-work
    target: /sandbox/path
    type: overlay
    overlay-src:
      - /host/lower1
      - /host/lower2

# Read-only overlayfs union (at least two layers)
  - target: /sandbox/ro
    type: ro-overlay
    overlay-src:
      - /host/lower1
      - /host/lower2

# Overlayfs union with non-persistent writes (private tmpfs)
  - target: /sandbox/scratch
    type: tmp-overlay
    overlay-src:
      - /host/lower1

# OCI image as the read-only root, with a writable overlay on top (the image
# is materialized into the cache and never modified). `pull` defaults to
# "never"; `persist` defaults to true (persistent overlay); `reset` defaults
# to true (wipe the overlay each run). `target` is optional and defaults to
# "/" (the image is the whole root). An OCI image is the whole sandbox root, so
# there is only one: if the config also mounts "/" (e.g. `ro-bind / /`) an
# `oci` mount wins and the other "/" mount is discarded; a CLI `--oci-image`
# wins over any config "/".
  - image: ubuntu:24.04
    type: oci
    pull: newer
    persist: true
    platform: linux/amd64
    # reset defaults to true — wipe the writable overlay every run. Set
    # reset: false to carry it over for long activities (and pull: never so an
    # image update does not discard the upper level).

# Pull policy:
#   pull: never  (default) — never contact the registry; use the cached image,
#                error if it is not cached.
#   pull: newer  — resolve the image digest (network); if it changed since the
#                last materialization, re-pull and re-extract; otherwise reuse
#                the cache.
# Persist:
#   persist: true  (default) — the writable overlay (upper/) persists across
#                runs, so writes survive; it is discarded only when the image
#                digest changes.
#   persist: false — the writable overlay is a transient tmpfs, discarded on
#                exit.
# Reset:
#   reset: true  (default) — wipe the persistent overlay (upper/ and work/)
#                before each run, starting fresh from the cached image every
#                time (like a container).
#   reset: false — carry the persistent overlay over between runs for long
#                activities; pair with pull: never, because a re-pull (a
#                changed digest) always discards upper/.
# Platform:
#   platform: optional OCI platform, e.g. "linux/amd64" (default: host).
#
# The image is fetched and merged by **skopeo** (a system binary, like
# bubblewrap — install it to use OCI images) and Python's tarfile; the merged
# rootfs is cached under `$XDG_CACHE_HOME/agent-nook/oci/<ref>/`
# (default `~/.cache/agent-nook/oci/<ref>/`). The persistent overlay
# upper/work dirs also live there and are managed by agent-nook.
#
# PATH inside an OCI-rooted sandbox follows conventional container semantics:
# agent-nook sets a minimal PATH matching the image's own layout (only the bin
# dirs the image actually contains, e.g. `/usr/bin` for a minimal image,
# `/usr/sbin:/usr/bin` for a usrmerge image where `/bin` -> `/usr/bin`), rather
# than inheriting the host PATH. This is computed from the materialized image
# itself, so an explicit `PATH` via `--env PATH=...` (or `env_vars`) still wins.
```

CLI equivalents:
- `--bind SRC:DEST` → `type: bind`
- `--ro-bind SRC:DEST` → `type: ro-bind`
- `--dev-bind SRC:DEST` → `type: dev-bind`
- `--bind-try SRC:DEST` → `type: bind-try` (skipped if SRC is missing)
- `--ro-bind-try SRC:DEST` → `type: ro-bind-try` (skipped if SRC is missing)
- `--size SIZE --tmpfs TARGET` → `type: tmpfs` with optional `size`
- `--proc TARGET` → `type: proc`
- `--dev TARGET` → `type: dev`
- `--dir TARGET` → `type: dir`
- `--overlay SRC:WORKDIR:DEST` → `type: overlay` (with `source`, `workdir`)
- `--ro-overlay DEST` → `type: ro-overlay`
- `--tmp-overlay DEST` → `type: tmp-overlay`
- `--overlay-src SRC` → an entry in `overlay-src` of the next overlay mount
- `--oci-image REF` → `type: oci` with `image: REF` (the OCI reference: `docker://`, `oci:`, or `file:`). An OCI image becomes the sandbox root with a writable overlay on top; it is a single value (there is only one root). Set `platform`/`persist`/`reset` in the config file; override the pull policy with `--pull`. A `--oci-image` on the command line wins over any "/" mount in the config file. (Manage the image store itself — pull/list/rm — with the `image` subcommand, see [Image management](#image-management).)

Overlay mounts require a bubblewrap with overlay support (≥ 0.4.0) and, for
multi-layer unions, a Linux kernel ≥ 4.0. Layer order: `overlay-src` entries
are listed bottom to top (later entries shadow earlier ones); for `overlay`
mounts the `source` (RWSRC) layer sits above all of them and receives all
writes. The `workdir` of an `overlay` mount must be a directory on the same
filesystem as `source`; it is created when missing and reused across runs.

### Image management

The three commands below manage the **local OCI image store** — the same cache
that `run --oci-image` materializes from and reads into. Pulling an image up
front (or under a friendly name) keeps `run` fast and deterministic; `list`
inspects what is cached; `rm` discards a stale image. They operate on the shared
global cache (`$XDG_CACHE_HOME/agent-nook/oci/`), independent of any config file.

```bash
# Pull an image into the local store (default policy: newer — pulls only when
# the manifest digest changed, or when the image is not yet cached).
agent-nook image pull docker://alpine:3.19

# Pull under a friendly folder name (else the name is inferred from the URI,
# e.g. docker://alpine:3.19 -> alpine_3_19), then reuse it by that name.
agent-nook image pull docker://ghcr.io/foo/agent:latest --name myagent
agent-nook run --oci-image myagent python3 agent.py   # reuses the pulled image

# Pull policies (--policy, default: newer):
#   never  — never contact the network; use the cached image, error if uncached.
#   newer  — (default) pull only when the digest changed or the image is uncached.
#   always — always re-pull (ignore the cached digest).
agent-nook image pull --policy always docker://alpine:3.19

# List every cached image (name, stored reference, last updated) as an aligned table.
agent-nook image list

# Remove an image by name (folder) or by stored reference.
agent-nook image rm myagent
agent-nook image rm docker://alpine:3.19
```

`image pull` accepts any skopeo transport (`docker://`, `oci:`, `file:`), and
records the original reference so an image can be identified by name *or* by
reference. `image rm` resolves the name first, then the reference. The image is
fetched and merged by **skopeo** (a system binary, like bubblewrap — install it
to use OCI images); the merged rootfs is cached under
`$XDG_CACHE_HOME/agent-nook/oci/<ref>/` (default `~/.cache/agent-nook/oci/<ref>/`),
where the persistent overlay (`upper`/`work`) also lives.

### AI agent skills

agent-nook ships a **skill** — a `SKILL.md` file that teaches AI agents (Claude
Code, Codex, and other agentskills-compatible runtimes) how to use and configure
agent-nook: sandboxes, mounts, capabilities, secrets, OCI images. The skill is
generated from the installed CLI itself (its command tree and version), so it
always matches what you have installed.

```bash
# Install into the current project (.agents/skills, symlinked into .claude/skills)
agent-nook skills add

# Install for all projects (~/.agents/skills, symlinked into ~/.claude/skills)
agent-nook skills add -g

# Preview the generated skill without installing it
agent-nook skills preview

# Show what is installed where, and whether it is up to date
agent-nook skills list

# Re-sync managed installs after upgrading agent-nook
agent-nook skills update        # project installs
agent-nook skills update -g     # global installs

# Remove managed installs
agent-nook skills remove
agent-nook skills remove -g
```

Installs follow the cross-agent convention used by the `hf` CLI: the central
copy lives in `.agents/skills` (project) or `~/.agents/skills` (global), and a
symlink is created in `.claude/skills` / `~/.claude/skills` so Claude Code finds
it too (a copy is used on filesystems without symlink support). `--dest DIR`
installs into a custom skills directory (skipping the Claude symlink);
`--force` overwrites an existing install.

Installs are marked as managed by agent-nook, so `update` and `remove` only
touch directories agent-nook owns — user-placed skill dirs are never modified
or deleted. After upgrading agent-nook, a one-line hint (at most once every
24 h, on stderr) suggests `agent-nook skills update`; set
`AGENT_NOOK_DISABLE_SKILL_HINT=1` to silence it.

### Optional mount flags

Bind-family mounts (`bind`, `ro-bind`, `dev-bind`) support two optional flags
that control how the **host source path** is handled before the sandbox starts:

- **`create-source`** (default: `false`): if `true`, the host source path is
  created when it does not exist yet, including any missing parent
  directories. Must be a boolean. Without it, a missing source makes bwrap
  fail.
- **`create-as`** (default: `"dir"`): what `create-source` creates — `dir`
  (a directory) or `file` (an empty file; parent directories are created as
  needed). Only valid when `create-source: true`.

> Prefer the `bind-try`, `ro-bind-try` and `dev-bind-try` mount types when you
> want to tolerate a missing source instead of creating it: those variants
> mirror bwrap's native `--bind-try`/`--ro-bind-try`/`--dev-bind-try` and are
> silently skipped when the source does not exist. `create-source`/`create-as`
> are **not** valid on the try variants — a try mount never creates a source.

```yaml
# Create a missing directory (incl. parents) before the sandbox starts
mounts:
  - source: /data/agent
    target: /workspace
    type: bind
    create-source: true

# Create a missing empty file (parents as needed)
  - source: /data/agent/agent.yaml
    target: /workspace/agent.yaml
    type: bind
    create-source: true
    create-as: file
```

### Supported namespace types

Six namespaces can be unshared (isolated):

```yaml
unshare:
  pid: true      # Isolate process tree
  uts: true      # Isolate hostname/domainname
  ipc: true      # Isolate inter-process communication
  cgroup: true   # Isolate cgroup hierarchy
  user: true     # Isolate user IDs
  network: true  # Isolate network stack (implies UTS and IPC)
```

CLI equivalents:
- `--unshare-pid`
- `--unshare-uts`
- `--unshare-ipc`
- `--unshare-cgroup`
- `--unshare-user`
- `--unshare-net` (also enables `--unshare-uts` and `--unshare-ipc`)

### Capabilities: what the environment must provide

agent-nook runs unprivileged and drops **all** capabilities by default, so the options you can use depend on the identity and capabilities the current environment gives you. Three cases matter:

| Case | Identity | What the environment must provide |
|---|---|---|
| Host root, default (`uid`/`gid` unset) | the host user | **nothing** — bwrap forces a user namespace and maps `<uid> <uid> 1` |
| Host root, `--uid 0 --gid 0` | root | `CAP_SETFCAP` to nest bwrap *with* a user namespace; `CAP_SYS_ADMIN` to nest it *without* one |
| OCI image root | root `0:0` (an image with no `USER` runs as root) | `CAP_DAC_OVERRIDE` to write into read-only paths such as `/usr/bin` (`0555 dr-xr-xr-x`) |

Notes:

- **`CAP_SETFCAP` must be granted to the outer sandbox.** The kernel snapshots it from the parent namespace when the child user namespace is created, so granting it only inside is too late. `CAP_SETUID`/`CAP_SETGID` are not enough — the kernel rejects the uid-0 mapping before it checks them.
- **`CAP_DAC_OVERRIDE` is what makes package installs work** inside an OCI root: without it `dnf install` cannot write into `/usr/bin` and fails with `Permission denied`. It is not needed for a host/bind root, where the sandbox runs as the host user.
- **A capability outside the bounding set cannot be granted** — `--cap-add CAP_X` silently does nothing if `CAP_X` is absent from `CapBnd`.

Check the environment before choosing options:

```bash
id -u; id -g
grep ^Cap /proc/self/status
capsh --decode=$(awk '/^CapEff/{print $2}' /proc/self/status)   # needs libcap
unshare --user --map-root-user true && echo "userns OK"
```

| bwrap error | Missing capability |
|---|---|
| `setting up uid map: Operation not permitted` | `CAP_SETFCAP` on the outer sandbox |
| `Creating new namespace failed: Operation not permitted` | `CAP_SYS_ADMIN` (privileged path), or user namespaces disabled on the host |
| `Permission denied` writing inside an OCI root | `CAP_DAC_OVERRIDE` |

Nesting a sandbox inside a sandbox is possible but not the default and rarely useful — an OCI-rooted sandbox is already a throwaway root where you are root. Like podman, it requires opting in by granting the capability above.

### Example: Running an agent with specific capabilities

```bash
# Allow the agent to read from host directories but restrict system access
agent-nook run \
  --bind /home/enrico/data:/data \
  --ro-bind /var/lib/docker:/docker-data \
  --env DOCKER_DATA=/docker-data \
  --env HOME=/data/home \
  python3 my_agent.py
```

### Example: Dropping all capabilities

```bash
agent-nook run --cap-drop ALL --chdir /workspace python3 agent.py
```

### Example: Full isolation

```bash
agent-nook run \
  --cap-drop ALL \
  --unshare pid,ipc,uts,user \
  --chdir /sandbox \
  --env HOME=/sandbox/home \
  --env PATH=/usr/bin:/bin \
  python3 safe_agent.py
```

## Secrets

Secrets let you make sensitive values (API tokens, SSH keys, PEM files) available **inside** the sandbox without ever putting them on the command line or in the logs.

Each secret is:

1. Read on the **host** — from a file, or from the stdout of a host command (run with no shell).
2. Written to a private temp file (mode `0600`) inside a per-run private directory (mode `0700`) under `$XDG_RUNTIME_DIR/agent-nook` (falling back to `/tmp`).
3. **Read-only** bind-mounted into the sandbox at `/run/secrets/<name>`.
4. Removed on teardown.

Because the value is only ever bind-mounted (never passed via `--setenv` or exported as a host env var), it never appears in `ps`, in agent-nook's output, or in the logs — even with `-v`/`--verbose` (which logs the full `bwrap` command, including the temp-file *paths*, but not the secret *bytes*).

```bash
# From a host file — mounted read-only at /run/secrets/gh-token
agent-nook run --secret gh-token=/home/enrico/.config/gh/token python3 -c "print(open('/run/secrets/gh-token').read())"

# From a host command — its stdout becomes the secret value (no shell involved).
# Quote the whole NAME=cmd:ARGS so the words stay one --secret value:
agent-nook run --secret "gh-token=cmd:gh auth token" python3 -c "print(open('/run/secrets/gh-token').read())"

# Also export it inside the sandbox as an env var (opt-in)
agent-nook run --secret "gh-token=cmd:gh auth token" --secret-env gh-token=GH_TOKEN \
    python3 -c "import os; print(os.environ['GH_TOKEN'])"
```

### Config file

The same secrets can be declared in the config file under `secrets:`:

```yaml
secrets:
  - name: gh-token          # -> /run/secrets/gh-token
    command: "gh auth token"   # host command; stdout = secret value
    env: GH_TOKEN              # optional: also export as GH_TOKEN
  - name: ssh-key             # -> /run/secrets/ssh-key (file-only)
    file: ~/.ssh/id_ed25519
```

### Field reference

| Field | Required | Description |
|---|---|---|
| `name` | yes | Filename-safe secret name; any path components are stripped, so `name` is used as the final `/run/secrets/<name>` path |
| `file` | one of `file`/`command` | Read a host file's contents (preserving newlines and binary content) |
| `command` | one of `file`/`command` | Run a host command; its stdout becomes the secret value (tokenized with `shlex`, no shell, and a single trailing newline is stripped). Prefix with `cmd:` on the CLI, e.g. `--secret "gh-token=cmd:gh auth token"` (quote the whole value so the words stay one `--secret` arg) |
| `env` | no | When set, the secret is also exported inside the sandbox under that variable name. Omit for a file-only secret |

On the CLI, `--secret NAME=SOURCE` and `--secret-env NAME=VAR` repeat for multiple secrets. A `--secret-env` name must match a `--secret` already declared, or agent-nook exits with an error.

## Orchestration

Some agents need helper processes that must be alive while the sandbox runs — typically a bridge that exposes a stdio MCP server over a socket. The `orchestration:` key declares host-side commands that agent-nook starts **before** the sandbox and stops again after the sandbox exits.

```yaml
orchestration:
  - command: "stdio-bridge --listen ${STDIO_SOCKET_PATH} -- node /opt/mcp/index.js"
    track-socket: true
```

### Socket naming (runtime-generated)

When an entry sets `track-socket: true`, agent-nook **generates a unique socket name at run time** — `{name}-{pid}-{counter}.sock` — and wires it into both the host command and the sandbox. This makes running multiple `agent-nook` processes in parallel safe: each process gets its own socket even when the config string is identical.

- The placeholder `${STDIO_SOCKET_PATH}` (the full host path, e.g. `/tmp/agent-nook/test-1234-0.sock`) is substituted into the command **before** it is executed. The basename `${STDIO_SOCKET_NAME}` (e.g. `test-1234-0.sock`) is available too, for cases where only the name is needed. The directory `${STDIO_SOCKET_DIR}` (e.g. `/tmp/agent-nook`, the directory the socket is reserved in) is also available.
- The sandbox receives the same path as the `STDIO_SOCKET_PATH` environment variable, and the socket is bind-mounted inside the sandbox at `/run/<name>` (the default config mounts `/run` as a tmpfs, so this works without extra setup). Inside the sandbox, `stdio_stub.py` reads `STDIO_SOCKET_PATH` — no hard-coded path in the command.
- The sandbox-side stdio stub (`stdio_stub.py`) is bind-mounted into the sandbox at `/run/stdio_stub.py` automatically — agent-nook resolves the stub's installed host path and mounts it there. The sandboxed command runs `python3 /run/stdio_stub.py`, needing no agent-nook install and importing nothing from agent-nook, so it works on any base image.
- For a config with a single tracked entry, the env var is `STDIO_SOCKET_PATH`. If an entry tracks multiple sockets, they are numbered `STDIO_SOCKET_PATH1`, `STDIO_SOCKET_PATH2`, … in config order.
- The socket lives in `$XDG_RUNTIME_DIR/agent-nook` (falling back to `/tmp`), created with mode `0700` so a local user can't sniff a bridge socket.
- `${STDIO_SOCKET_PATH}` is a **run-time** substitution: it is left as-is by config load. The loader never expands it (even if `STDIO_SOCKET_PATH` happens to be set in the host environment, as it is inside the sandbox), because the orchestrator fills it with the actual path at execution time.
- For a container command (e.g. `podman run ... -v ${STDIO_SOCKET_DIR}:/app:z --name ${STDIO_SOCKET_NAME}`), mount the **directory** `${STDIO_SOCKET_DIR}` rather than the socket itself — the socket file does not exist when the container is created, but the directory does. `${STDIO_SOCKET_NAME}` gives the socket's basename so the container can build the path inside (`/app/<name>`).

### Entry fields

| Field | Required | Description |
|---|---|---|
| `command` | yes | Command to run on the host as a **single string** (no shell; tokenized into arguments with `shlex` — e.g. `"stdio-bridge --listen ${STDIO_SOCKET_PATH} -- node index.js"`). Wrap arguments that contain spaces or shell metacharacters in quotes |
| `track-socket` | no | If `true`, agent-nook generates a unique socket name at run time and wires it into the command (via `${STDIO_SOCKET_PATH}` / `${STDIO_SOCKET_NAME}` / `${STDIO_SOCKET_DIR}` placeholders) and the sandbox (as the `STDIO_SOCKET_PATH` env var + a bind-mount at `/run/<name>`). Defaults to `false` — a boolean only; `udp:` has no meaning here |
| `wait-timeout` | no | Seconds to wait for the generated socket to become ready (default: `30`). On timeout agent-nook exits non-zero and stops every orchestration command — the sandbox never starts |
| `keep` | no | If `true`, the command is not stopped when the sandbox exits (default: `false`). Use for processes you manage yourself |

Unknown keys are rejected; `command` must be a non-empty string (tokenized with `shlex`, so arguments with spaces or shell metacharacters are wrapped in quotes).

### Worked example: bridging a stdio MCP server

agent-nook ships two standalone, stdlib-only helper scripts (no agent-nook imports — they are safe to copy into a container image):

- `stdio_bridge.py` — runs a stdio MCP server on the host and exposes it over a unix/TCP socket. Each client connection gets its own server child process; the child is terminated when the client disconnects. It is installed as the `stdio-bridge` console command when agent-nook is installed.
- `stdio_stub.py` — runs **inside** the sandbox: bridges the sandboxed command's stdio to the socket, so the agent can talk to the MCP server as if it were a local stdio process. It reads the socket path from the `STDIO_SOCKET_PATH` environment variable (or an explicit `--socket` argument, for manual runs). agent-nook bind-mounts it into the sandbox at `/run/stdio_stub.py`, so it is run there as `python3 /run/stdio_stub.py` — no agent-nook install needed on the sandbox side.

Host side, in the config:

```yaml
orchestration:
  - command: "stdio-bridge --listen ${STDIO_SOCKET_PATH} -- node /opt/mcp/index.js"
    track-socket: true
```

Inside the sandbox, run the stub in place of the server (no socket path in the command — it comes from the env var; the stub itself is bind-mounted at `/run/stdio_stub.py`):

```bash
agent-nook run python3 /run/stdio_stub.py
```

### Lifecycle

1. agent-nook starts every orchestration command on the host (they inherit agent-nook's stdio, so e.g. bridge logs appear in agent-nook's output and log file).
2. It waits for each generated socket to become ready (unix: the file exists and is a socket; TCP: a connection succeeds), up to each entry's `wait-timeout`.
3. The sandbox starts, with `STDIO_SOCKET_PATH` set and the socket bind-mounted at `/run/<name>`.
4. When the sandbox command exits, agent-nook stops every non-`keep` entry: SIGTERM, then SIGKILL after 5 seconds if still running. A bridge that stopped cleanly also unlinks its unix socket file; agent-nook cleans up any socket that leaked (e.g. after a SIGKILL/crash).

If a socket never becomes ready (or a placeholder is unresolved), agent-nook exits non-zero **without starting the sandbox** and stops every orchestration command.

## Secrets

Pass secrets (API tokens, keys, credentials) into the sandbox **without** exposing them. Two naive approaches are unsafe: putting a secret on the command line (`--setenv` / `--env`) shows it in `ps` and in the logs; bind-mounting a host file directly exposes the host path, permissions, and can't target a not-yet-existing path.

The `secrets:` key solves both. agent-nook materializes each secret on the host to a private `0600` temp file inside a per-run `0700` directory (`$XDG_RUNTIME_DIR/agent-nook`, falling back to `/tmp`), reads-only bind-mounts it into the sandbox at `/run/secrets/<name>`, and removes the temp dir on teardown. The secret value never appears on a command line or in an environment variable on the host, so it does not show up in `ps` or the logs.

```yaml
secrets:
  - name: gh-token          # -> /run/secrets/gh-token
    command: "gh auth token"   # host command; its stdout is the secret value
    env: GH_TOKEN              # optional; also export inside the sandbox as GH_TOKEN
  - name: ssh-key             # -> /run/secrets/ssh-key (file-only)
    file: ~/.ssh/id_ed25519
```

### Fields

| Field | Required | Description |
|---|---|---|
| `name` | yes | Destination filename under `/run/secrets/`. Any path components are stripped (filename-safe). |
| `command` | one of | Host command whose **stdout** becomes the secret value. Given as a single string, tokenized into arguments with `shlex` (no shell runs on the host for it). Mutually exclusive with `file`. |
| `file` | one of | Host file whose contents become the secret value. Mutually exclusive with `command`. |
| `env` | no | Variable name to export inside the sandbox (opt-in). When omitted, the secret is file-only — no env var is set. |

Exactly one of `command` / `file` is required. Unknown keys are rejected.

### CLI

The same secrets can be supplied from the command line (repeatable):

```bash
# command source (cmd: prefix), exported as GH_TOKEN
agent-nook run --secret gh-token=cmd:gh auth token --secret-env gh-token=GH_TOKEN \
  python3 agent.py

# file source, file-only
agent-nook run --secret ssh-key=~/.ssh/id_ed25519 python3 agent.py
```

`--secret NAME=SOURCE`: `SOURCE` is a host file path, or `cmd:<command>`.
`--secret-env NAME=VAR`: export that secret inside the sandbox as `VAR`.

### How it works

1. For each secret, agent-nook reads the value: from the host file (`file:`) or by running the host command (`command:`) and capturing its stdout.
2. The value is written to a private temp file (`0600`) in a per-run temp directory (`0700`).
3. The temp file is read-only bind-mounted into the sandbox at `/run/secrets/<name>`. If any secret sets `env`, a thin Python wrapper (bind-mounted into the sandbox) exports the secret files under their `env` names before exec'ing the command — no shell, so no escaping issues.
4. On teardown, the temp directory (and everything in it) is removed.

The DEBUG bwrap log shows the temp-file and target **paths** (inside the `0700` temp dir), never the secret bytes.

## Technical Details

### How we sandbox

- **Filesystem isolation**: Agent's view of the filesystem is restricted to a subset of host paths via bind mounts.
- **Capability restrictions**: Drops unnecessary Linux capabilities (e.g., `SYS_ADMIN`, `SYS_PTRACE`).
- **Network isolation**: Isolates the network namespace to prevent access to host network resources. Note: bubblewrap does NOT filter network traffic; it only isolates the network stack.
- **No root needed**: Works entirely in userspace using `--unshare-pid`, `--unshare-uts`, `--unshare-ipc`, `--unshare-cgroup`, `--unshare-user`, `--unshare-net` and `--die-with-parent`.

### Why bubblewrap?

Bubblewrap is the same technology behind Flatpak. It's a single binary that applies sandbox rules without requiring a container runtime. It's available out of the box on any distribution supporting Flatpak packages.

## Development

### Prerequisites

- Python 3.12 or newer
- bubblewrap (install via `dnf install bubblewrap`, `apt install bubblewrap`, `pip install bubblewrap-bin` or download from the [bubblewrap github releases](https://github.com/containers/bubblewrap/releases))
- **skopeo** (install via `dnf install skopeo`, `apt install skopeo`, or `pip install skopeo-bin`) — only required if you use OCI images (`oci` mounts / `--oci-image`, or `agent-nook image pull`); it fetches and merges the image into the cache. Python's `zstandard` library is required for zstd-compressed OCI layers.

### Setting up development

```bash
git clone https://github.com/enricotagliavini/agent-nook
cd agent-nook
pip install -e ".[dev]"

# Run tests
./run_tests.sh

# Lint and format (run with --check to verify without fixing, as CI does)
./run_lint.sh
```

### Continuous integration

A GitHub Actions workflow (`.github/workflows/tests.yml`) runs on every push and pull request:

- **`test`** — full test suite (`./run_tests.sh`) across a Python 3.12–3.14 matrix on `ubuntu-latest` runners. Integration tests launch real sandboxes, so the job installs `bubblewrap` and `skopeo` and lifts Ubuntu 24.04's default AppArmor restriction on unprivileged user namespaces (`kernel.apparmor_restrict_unprivileged_userns=0`).
- **`lint`** — `./run_lint.sh --check` (ruff lint + format verification).

## License

GPLv3 — see [`LICENSE`](LICENSE) for details.

## Contributing / Found a bug?

Contributions are welcome! Feel free to open an issue or a pull request.
