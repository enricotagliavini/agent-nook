# Plan: OCI image as the read-only `/` root with a writable overlay

**Status:** Draft — pending review
**Branch:** `feature_oci_image` (currently at `main`, clean working tree)
**Based on:** validated spike — see "Feasibility" below.

## Problem
The sandbox root `/` is always the host filesystem (via `--ro-bind`/`--dev-bind`
of `/`). There is no way to run the agent inside a self-contained, reproducible
root filesystem (e.g. an OCI image) while still allowing the agent to write
anything — without touching the host or the original image.

## Approach (locked)
Use an **OCI image as a merged, single root filesystem mounted read-only at `/`
via `--overlay-src`, with a writable overlay on top** so the agent can modify
anything. The image itself is never touched; writes go to the overlay upper.

```
bwrap --ro-bind / / --unshare-user ... \
      --overlay-src <merged-rootfs> \
      --overlay <upper> <work> / \
      --proc /proc --dev /dev --tmpfs /run \
      <command>
```

- **`--overlay-src <merged-rootfs>`** — the merged image rootfs is the read-only
  lower bound of the overlay at `/`.
- **`--overlay <upper> <work> /`** — a writable overlay on top; writes go to
  `<upper>`, the image stays untouched.
- The existing `overlay`/`tmp-overlay` mount types in `config.py` already emit
  exactly these bwrap args; this feature **materializes the rootfs** then emits
  the mount.

### Why this works (feasibility — proven)
A series of `bwrap` spikes (on this machine, `bwrap 0.12.0`, no root) proved:

1. **Unprivileged overlayfs at `/` works.** `--overlay-src L --overlay U W /`
   mounts an overlay with `L` read-only and `U` writable; writes land in `U`,
   `L` is never modified. (`--tmp-overlay /` also works and is bwrap-managed.)
2. **Per-layer overlay dirs don't compose.** Two separate `--overlay-src` layer
   dirs do **not** apply cross-layer `.wh.` whiteouts (overlayfs only processes
   whiteouts within one `--overlay-src` chain). So per-layer dirs are out.
3. **Merged rootfs + explicit Python whiteouts works.** Extract all layers
   bottom→top into a **single** rootfs, processing `.wh.` files as explicit
   deletes. Final spike output confirmed it end-to-end:
   ```
   foo=DELETED-whiteout     ← cross-layer deletion handled in Python
   bar=PRESENT
   ```
4. **skopeo pulls to an OCI layout + dedups.** `skopeo copy docker://REF oci:layout`
   pulls an image to an OCI layout; skopeo's blob store dedups shared blobs. The
   layout's `index.json` → platform-matched manifest → `layers` gives us each
   layer digest + mediaType.
5. **Digest comparison.** `skopeo inspect docker://REF --format '{{.Digest}}'`
   gives the resolved manifest digest — the value to compare for "up to date"
   (mtime is unreliable; this is podman's model).

**Decision: skopeo (transport + digest) + Python per-layer merge (single
rootfs, explicit whiteouts), NOT umoci** (umoci needs an `references` field in
`index.json` that skopeo's OCI layout omits; 6 manual attempts failed).

### On-the-fly piping — NOT possible with this skopeo (locked)
The user asked whether layers (which are tar archives) could be **piped** from
skopeo straight into the extractor, avoiding any on-disk staging. We verified
against the installed skopeo (`skopeo-1.22.3`, fc44; a build also missing
`skopeo version`/`skopeo digest`):

- The tar transport that **streams to stdout** in standard skopeo is **`docker-tar:`**
  (`docker-tar:stdout` / `docker-tar:-`). It is **absent** here — `docker-tar`
  is reported as an `unknown transport`. The tar-writer present in this build is
  **`tarball:`**, and it is **read-only** ("`tarball:` locations can only be read
  from, not written to") — so it can't be a pull destination or stream to stdout.
  (There is **no** `tario:` transport — that name was a mistake; `docker-tar:` is
  the real streaming tar transport.)

So there is no way to stream layers to a Python stdin reader. **Fallback:
transient disk staging** (below), fully cleaned up on completion *and* on
Ctrl+C (signal/atexit handlers). This is disk (not RAM), deleted before publish,
and never a persistent double version.

## Storage model (locked)
### On disk (production) — XDG cache, real disk, NO tmpfs
Images are **large**; extracting them into `$XDG_RUNTIME_DIR`/tmpfs would
consume RAM. Production extraction and the persistent cache live on **real disk**
at the XDG cache location.

- **Cache dir = `$XDG_CACHE_HOME/agent-nook`.** Per the XDG base dir spec,
  `$XDG_CACHE_HOME` defaults to `$HOME/.cache` when unset, so the default is
  `$HOME/.cache/agent-nook` (real disk). **No custom env var** for the cache
  location; tests that need tmpfs set `XDG_CACHE_HOME` to a tmpfs path (the
  standard XDG way).
- **Per-image layout:**
  ```
  <cache>/oci/<sanitized-ref>/
      lower/                # merged rootfs (published, read-only lower)
      upper/                # writable overlay upper (PERSISTENT; snapshot)
      work/                 # overlay work dir (same fs as upper)
      meta.json             # {reference, manifest_digest, platform, updated_at}
  <cache>/.staging/         # hidden; transient per-update staging (swept)
      <uuid>/
          layout/           # skopeo OCI layout (transient blobs)
          rootfs/           # merged rootfs being built (transient)
  ```
- **No double version.** After extraction the `.staging/<uuid>/` tree is deleted,
  so the persistent cache holds **only** the merged rootfs (`lower/`) + `upper/`
  + `meta.json`. The OCI layers never coexist with the extracted version on disk
  at rest. (There is a *transient* overlap of layout + rootfs inside
  `.staging/` during a single update — unavoidable to extract, deleted before
  publish.)

### Upper level (writable) — persistent, discarded on update
- `upper/` is **persistent** (real disk): it survives across runs, so the agent's
  changes to `/` are snapshotted and reused — the "writable overlay" the user
  wants.
- **On image update (digest changed), the persistent `upper/` is discarded**
  (it was written against the old lower layers and is now invalid). A fresh
  empty `upper/` is created so the next run starts clean.
- On no-update (digest unchanged), `upper/` is preserved (snapshot kept).

### Update / "up to date" check (locked)
1. `skopeo inspect docker://REF --format '{{.Digest}}'` → resolved manifest digest.
2. Compare to `meta.json.manifest_digest`.
   - **Same** → image is up to date: no pull, no extraction. Use `lower/` as-is.
   - **Different** → update: pull → extract → publish → discard old `upper/`.
3. **Offline fallback:** if `skopeo inspect` fails (no network), warn and use the
   cached image (don't error) — the cache is already a valid, up-to-date snapshot.

### Pull policy (locked) — like podman `--pull`
Two policies (podman's `always` is intentionally **not** implemented):

- **`never`** (default): never check the network. Use the cached image only.
  If the image is **not cached**, error with a clear message. To update under
  `never`, the user **explicitly requests** it via `--pull newer` (per run) or by
  setting `pull: newer` in config.
- **`newer`**: check the digest (network). If a newer manifest exists, pull +
  update automatically; otherwise use the cache (no re-download).

Configured per mount (`pull:`) and overridable per run (`--pull never|newer`).
Under `never` the network check is skipped entirely (faster + offline-friendly).

## Extraction (locked)
Python (`tarfile`) reads each layer from the skopeo OCI layout, bottom→top, into a
single merged rootfs:

- **Resolve layers:** `index.json` → pick the manifest matching `platform`
  (multi-arch) → `layers` list (each has digest + mediaType).
- **Per layer:** read the blob (`blobs/<digest-with-slash>`), decompress by
  mediaType (gzip via stdlib `gzip`; zstd via the permanent `zstandard` dep) →
  `tarfile` → extract into the merged rootfs staging dir.
- **Whiteouts:** after applying each layer, process `.wh.*` entries as explicit
  deletes (`.wh.<name>` → delete `<name>`; `.wh..wh..opq` → opaque whiteout).
  This is what makes cross-layer deletions visible through the overlay (proven in
  the spike).
- **Absolute symlinks:** OCI rootfses contain absolute symlinks (e.g.
  `usr` → `/usr/lib/...`); `tarfile` rejects these by default. Use a filter that
  allows absolute links but still guards path traversal (a `fully_trusted`-style
  filter restricted to the target rootfs).
- **Atomic publish:** extract into `.staging/<uuid>/rootfs`, then atomically swap
  into `lower/` (rename old `lower` → `lower.bak-<ts>`, rename staging `rootfs` →
  `lower`), discard old `upper/`, create fresh empty `upper/`, write `meta.json`,
  then delete `.staging/<uuid>/`.
- **Cleanup on Ctrl+C:** register signal (`SIGINT`/`SIGTERM`) + `atexit` handlers
  that remove the in-progress `.staging/<uuid>/` tree so a killed run never
  leaves staging or a half-published `lower.bak-<ts>` behind. The periodic sweep
  (below) is a backstop for anything a handler misses.

## Config schema
```yaml
mounts:
  - type: oci                       # new mount type
    image: docker://alpine:3.19     # required; OCI reference (docker://, oci:, file:)
    target: /                       # optional; defaults to "/" for an OCI root
    platform: linux/amd64           # optional; multi-arch selection (default: host)
    pull: never                     # optional; never | newer (default: never)
    persist: true                   # optional; upper survives runs (default true)
```

- `type: oci` — new, added to `_VALID_MOUNT_TYPES`.
- `image` — required; the OCI reference. `docker://` (pull from registry),
  `oci:/path/to/layout`, or `file:/path/to/archive`.
- `target` — optional; defaults to `/` (an OCI image *is* the root). A
  non-empty string is accepted as-is; a different value is allowed though
  unusual.
- `platform` — optional; multi-arch selection (matched against `index.json`
  manifests; defaults to host platform).
- `pull` — optional; `never` (default) or `newer` — see "Pull policy".
- `persist` — optional; `true` (default) → persistent `upper/` (snapshot),
  `false` → transient (bwrap `--tmp-overlay`, upper discarded at exit). Useful for
  ephemeral/test runs.

## How it's wired (mirrors the socket / secrets feature)
- `config.py`: add `Mount` fields `image`, `platform`, `pull`, `persist`;
  `Mount.build()` dispatches to a new `_build_oci_args()` for type `oci`.
  `Mount.build()` for `oci`:
  - validates `image` set, `target` defaults to "/" (non-empty string
    accepted as-is), `pull` ∈ {never,newer}, `persist` is bool;
  - calls the OCI module to materialize → returns `(lower, upper, work)`;
  - emits `--overlay-src lower` then (persist) `--overlay upper work target`
    or (transient) `--tmp-overlay target`.
- `sandbox/oci.py` (new): `materialize(mount, cache_dir, pull) -> MaterializedRoot`
  (policy-aware: `never` skips the network check; `newer` compares digests and
  re-materializes only if newer), `resolve_digest(reference, platform) -> str`,
  `extract_merged(layout_dir, rootfs_dir)`; cleanup + sweep.
- `config/loader.py`: `_parse_mounts` handles oci fields; "oci" added to
  `_VALID_MOUNT_TYPES`.
- `sandbox/builder.py`: `build_mounts_order()` calls `Mount.build()` for `oci`
  (materialization happens here, same as `create_source` in Layer 8).
- `sandbox/bwrap_sandbox.py`: materialize OCI mounts (Layer 7/8) before `build()`;
  OCI staging cleanup in `finally` (like socket/orchestration cleanup).
- `__main__.py`: `--oci-image REF` + `--pull never|newer` (override);
  parsed in `_merge_cli_overrides`.
- `config/sandbox.yaml` + `README.md`: docs / examples.

## Dependencies & CI (locked)
Runtime deps are a **system binary** (`skopeo`, like `bwrap`) and a **Python
package** (`zstandard`); both must be declared in `pyproject.toml` *and*
provisioned in the GitHub workflow, or the OCI tests fail on CI.

- **skopeo — system binary, not a pip dependency.**
  - **CI (`.github/workflows/tests.yml`):** `sudo apt-get install -y skopeo`
    alongside bubblewrap, so the OCI e2e tests can run.
  - **Tests:** guard every OCI e2e test with `shutil.which("skopeo")` (mirroring
    the existing `bwrap` guard) — skip if skopeo is absent, so the suite still
    passes on machines without it.
  - **Docs:** document skopeo as a required runtime dependency in the README
    (alongside bwrap).
- **zstandard — permanent (required) Python dependency.** zstd is an OCI-standard
  layer compression and is common on native `oci:`/`file:` images; gzip alone
  cannot decode zstd layers, so the dep is required (not optional). (Docker
  `docker://` layers are gzip by spec, so gzip suffices there — but the feature
  supports native OCI images, which may be zstd.) gzip is stdlib.
  - **pyproject.toml:** add to core `dependencies` alongside pyyaml
    (`["pyyaml>=6.0", "zstandard>=0.19"]`). No separate extra.
  - **CI:** `pip install -e ".[dev]"` already installs core deps → zstandard is
    present, so the zstd-layer test runs unconditionally (no import guard/skip).

## Phases (checkpoint = `./run_tests.sh` + `ruff check src/ --fix` + `ruff format src/`)

### Phase 1 — Config schema: `Mount` oci fields + loader parsing [CHECKPOINT]
- `config.py`: `Mount.image`, `Mount.platform`, `Mount.pull`, `Mount.persist`;
  `Mount.build()` → `_build_oci_args()` (validates image set, target == "/",
  pull ∈ {never,newer}, persist bool).
- `loader.py`: "oci" in `_VALID_MOUNT_TYPES`; `_parse_mounts` handles oci fields
  (image required, target must be "/", platform/pull/cache strings, persist bool,
  unknown per-entry keys rejected).
- `tests/config/test_mount_oci.py`: image required; target must be "/";
  platform/pull/persist types + defaults; unknown-key rejection.

### Phase 2 — OCI module: fetch / extract / merge / publish [CHECKPOINT]
- New `sandbox/oci.py`:
  - `resolve_digest(reference, platform) -> str` (skopeo inspect; offline → cached).
  - `materialize(mount, cache_dir, pull) -> MaterializedRoot` (policy-aware:
    `never` = use cache / error if absent; `newer` = compare digest, re-materialize
    only if newer → pull to disk staging → extract → publish (swap lower,
    discard+recreate upper on update, update meta.json)).
  - `extract_merged(layout_dir, rootfs_dir)` (Python tarfile, per-layer merge,
    explicit whiteouts, absolute-symlink filter, gzip/zstd media handling).
  - `cleanup(cache_dir)` / `sweep(cache_dir)` (best-effort rmtree of stale
    `.staging/*` and `lower.bak-*`).
  - Signal/atexit cleanup of the in-progress staging tree (Ctrl+C safety).
- Tests: digest comparison (hit/miss), whiteout handling + merge order,
  publish swap + upper discard on update, cleanup/sweep, offline fallback,
  gzip + zstd layers (zstandard is a permanent dep), absolute-symlink
  extraction, pull policy (`never` skips network / errors if uncached;
  `newer` auto-pulls).

### Phase 3 — Builder plumbing [CHECKPOINT]
- `builder.py` `Mount.build("oci")`: materialize, emit overlay args
  (`--overlay-src lower --overlay upper work /` persist; `--tmp-overlay /`
  transient).
- `tests/sandbox/test_builder_oci.py` (monkeypatch-bwrap): materialize called,
  correct overlay args, transient vs persistent.

### Phase 4 — bwrap_sandbox wiring [CHECKPOINT]
- `bwrap_sandbox.run()`: materialize OCI mounts before `build()`; OCI staging
  cleanup in `finally`.
- Tests: materialize called before build; cleanup in finally.

### Phase 5 — CLI [CHECKPOINT]
- `__main__.py`: `--oci-image REF` (single value) + `--pull never|newer` (override);
  `_merge_cli_overrides` parses the oci mount (image); platform/persist stay in the config file.
- CLI tests: parsing + merge.

### Phase 6 — Docs + e2e + verify [FINAL]
- README OCI section (incl. skopeo as a required runtime dep) + default
  `sandbox.yaml` example.
- CI: `apt-get install -y skopeo` in `tests.yml` (zstandard ships with core
  deps, so the zstd-layer test runs unconditionally).
- e2e (real bwrap, guarded by `shutil.which("bwrap")` + `shutil.which("skopeo")`):
  - alpine image mounts as `/`; `cat /etc/os-release` shows alpine;
  - write a file under `/` appears (writable overlay);
  - `pull: newer` re-pulls on digest change, discards old `upper/`, new image
    visible; `pull: never` errors if uncached and skips network if cached;
  - up-to-date (same digest) skips pull;
  - staging + blobs swept after exit (incl. after a simulated Ctrl+C); no
    persistent double version on disk.
- Full suite + `ruff check src/ --fix` + `ruff format src/`.

## Files touched
- New: `src/agent_nook/sandbox/oci.py`
- Changed: `config/config.py`, `config/loader.py`, `config/sandbox.yaml`,
  `sandbox/builder.py`, `sandbox/bwrap_sandbox.py`, `__main__.py`, `README.md`,
  `pyproject.toml` (add `zstandard` to core dependencies),
  `.github/workflows/tests.yml` (install skopeo)
- Tests: `tests/config/test_mount_oci.py`, `tests/sandbox/test_oci.py`,
  `tests/sandbox/test_builder_oci.py`, CLI tests, `tests/integration/test_oci_e2e.py`

## Notes / assumptions
- **Supported Python: 3.12+** (drop 3.10/3.11). 3.10 is EOL (Oct 2026) and
  current `zstandard` requires `>=3.11`; 3.11 is EOL Oct 2027, so 3.12 is the
  sensible floor. Implementation sets `requires-python = ">=3.12"`, CI matrix
  `["3.12","3.13","3.14"]`, ruff `target-version = "py312"`.
- **zstandard** is a permanent (required) Python dep — zstd is an OCI-standard
  layer compression common on native OCI images, so gzip alone is insufficient.
  Python 3.14 `tarfile` has native zstd support (PEP 774); 3.12/3.13 do **not**,
  so the external dep is required across the supported range (kept on 3.14 too
  for a single code path). gzip is stdlib.
- **Digest = resolved manifest digest** (`skopeo inspect --format '{{.Digest}}'`),
  the value compared for "up to date" (podman's model; not mtime).
- **No on-the-fly piping** with this skopeo (`docker-tar:` absent; `tarball:`
  read-only); transient disk staging is used instead and cleaned up on
  completion + Ctrl+C.
- **Extraction is disk-bound** (staging on real disk under the XDG cache, never
  in tmpfs/RAM); tests override `XDG_CACHE_HOME` to a tmpfs path.
- **No persistent host mounts**: everything is a plain directory tree mounted by
  bwrap inside its namespace.
- The DEBUG bwrap log shows the cache **paths** (e.g.
  `$HOME/.cache/agent-nook/oci/.../lower`), not image contents.
