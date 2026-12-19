# Plan: `image` subcommand — local OCI image management

**Status:** Draft — pending review
**Branch:** `feature_oci_images`
**Based on:** phase 1 (`plans/PLAN_oci_image.md`, implemented) — the `oci` mount
type materializes an image into the cache and manages it there. This phase adds
the **image store management commands** that podman/docker expose
(`pull` / `list` / `rm`), operating on that same cache.

## Problem

Phase 1 gave us `run --oci-image REF`, which materializes an image into
`$XDG_CACHE_HOME/agent-nook/oci/<sanitized-ref>/` and manages the persistent
overlay there — but there is **no way to inspect or manage that store from the
CLI**. You cannot list what's cached, pull an image ahead of time under a
friendly name, or delete a stale image. This plan adds an `image` subcommand
mirroring the podman/docker subset:

```
agent-nook image pull [--policy=never|newer|always] [--name=IMAGE_NAME] OCI_URI
agent-nook image list
agent-nook image rm IMAGE_NAME
```

## Storage model (reused from phase 1 — no change)

The image store already exists and already records what we need:

```
<XDG_CACHE_HOME>/agent-nook/oci/<sanitized-ref>/
    lower/                # merged rootfs (published, read-only lower)
    upper/                # writable overlay upper (persistent snapshot)
    work/                 # overlay work dir
    meta.json             # {reference, manifest_digest, platform, updated_at}
<XDG_CACHE_HOME>/agent-nook/.staging/<uuid>/   # transient (swept)
```

**Key fact (already true):** `meta.json.reference` stores the **original
OCI_URI** that was pulled. This is exactly what enables autodetection of the
correct `IMAGE_NAME` (folder) for a given reference — no new bookkeeping is
required. Confirmed in `sandbox/oci.py::_write_meta` and exercised by
`tests/sandbox/test_oci.py::test_publish_swaps_lower_and_discards_upper`.

- Per-image folder = `<cache>/oci/<sanitized-ref>`, where `_sanitize_ref`
  strips the transport prefix (`docker://`, `oci:`, `file:`) and replaces
  non-`[A-Za-z0-9._-]` with `_` (collapsing repeats). Two references that
  sanitize to the same name collide onto the same folder (the later pull
  overwrites) — this is inherent and already the behavior of `oci` mounts.
- `run --oci-image REF` resolves the folder as `_sanitize_ref(REF)` — see
  `materialize()` in `sandbox/oci.py`.

## The three subcommands

### `image pull [--policy=never|newer|always] [--name=IMAGE_NAME] OCI_URI`

Pulls/updates an image from a registry (or an `oci:` layout / `file:` archive —
any skopeo transport, same as phase 1) into the local cache.

- **`OCI_URI`** (positional): the OCI reference. A bare `alpine:3.19` is treated
  as `docker://alpine:3.19` (reuses `_skopeo_source`).
- **`--policy`** (`newer` default):
  - `never`: never contact the network and never update. If the image is already
    cached, use it as-is; if it is not cached, error clearly (you cannot download
    with `never`). Like podman `--pull=never`.
  - `newer` (default): resolve the digest (network); pull + re-extract + publish
    **only if** the digest changed since the last materialization, or the image
    is uncached. Otherwise report "up to date" and touch nothing. This is the
    idempotent, efficient default — an explicit `pull` never wastes a download
    when the image is already current.
  - `always`: unconditionally pull + re-extract + publish (ignore the cached
    digest), recording the new digest in `meta.json`. Like podman `--pull=always`.
- **`--name=IMAGE_NAME`** (optional): the folder name that holds the image, so
  two different references can coexist. If omitted, the name is **inferred from
  the URI** as `_sanitize_ref(URI)` (e.g. `docker://alpine:3.19` → `alpine_3_19`).
  A provided name is made filesystem-safe (see "Design decisions" below).
- **Records** the original `OCI_URI` in `meta.json.reference` (already how
  phase 1 writes meta) so `list`/`rm` can identify the image by reference even
  when a `--name` was used.

Offline behavior (`newer`/`always`): if `skopeo inspect` fails and a cached copy
exists, **warn and reuse the cache** (report "up to date"); if uncached, error
clearly. This mirrors phase 1's `newer` offline fallback. `never` never contacts
the network at all. The only difference between `newer` and `always` is the
**online** digest check (`always` skips it).

### `image list`

Lists every image in the cache, one per line, sorted by `IMAGE_NAME`:

```
IMAGE_NAME        REFERENCE                         DIGEST        PLATFORM        UPDATED_AT
alpine_3_19       docker://alpine:3.19          sha256:…      linux/amd64     2026-12-09T…
myagent           ghcr.io/foo/agent:latest      sha256:…      linux/arm64     2026-12-08T…
```

- `IMAGE_NAME` is the folder name (the key `rm` takes).
- `REFERENCE` / `DIGEST` / `PLATFORM` / `UPDATED_AT` come from `meta.json`.
- An **orphaned folder** (exists but `meta.json` missing/corrupt, e.g. a killed
  run before publish) is shown with a blank reference so it can still be removed.
- An empty/absent cache prints a "no images cached" line.

### `image rm IMAGE_NAME`

Removes an image's folder (`lower/`, `upper/`, `work/`, `meta.json`) from disk.

- **`IMAGE_NAME`** is resolved **name first, then URI** (first match wins):
  1. an exact folder `<cache>/oci/<IMAGE_NAME>` (a previously-pulled image name);
     else
  2. a folder whose `meta.json.reference` equals `IMAGE_NAME` exactly (a stored
     URI); else
  3. a folder whose `_sanitize_ref(reference)` equals `_sanitize_ref(IMAGE_NAME)`
     (handles the `alpine:3.19` vs `docker://alpine:3.19` transport discrepancy).
- Non-interactive: no confirmation prompt (matches the "no interactive shell
  commands" constraint and podman's non-`-f` removal of a free image). Prints
  what it removed; errors (exit 1) if no image matches.

### Integration with `run --oci-image`

`run --oci-image X` is updated to resolve `X` the same name-first way:

- If `<cache>/oci/X` already exists as an image **name** (folder), use that
  folder and the image's **stored** `meta.reference` (and `meta.platform`) for
  the digest/policy check — so a named image pulled via `image pull --name=X`
  (or a plain `image pull`) is reused by `run --oci-image X`.
- Otherwise `X` is treated as a **URI** and resolved exactly as before
  (`_sanitize_ref(X)` → pull/refresh per the mount's `pull` policy).

This is necessary because the digest check calls `skopeo inspect <reference>`:
a bare folder name (e.g. `myagent`) is not a valid registry reference, so it must
be rewritten to the stored URI before the network call. The rewrite lives in a
shared `_resolve_image_target(cache, target) -> (reference, image_dir, platform)`
helper in `sandbox/oci.py`, used by both `materialize()` (the run path) and
`remove_image()` (the `rm` path). `run`'s CLI wiring is unchanged — `--oci-image
X` still becomes `Mount(image=X)`; the resolution happens inside `materialize()`.

## Design decisions & potential problems (design review)

The plan explicitly asked to surface inconsistencies. Findings below, with the
chosen resolution for each.

1. **Do we already record the OCI_URI? — Yes.** `meta.json.reference` is written
   by `_write_meta` on every publish. Autodetection of `IMAGE_NAME` from a
   reference is therefore already possible via a `meta.json` scan. **No new
   field is needed.** This is the foundation for `list` and `rm`-by-reference.

2. **`run --oci-image X` reuses a named image when `X` is its name.** `X` is
   resolved **name first**: if `<cache>/oci/X` exists as an image folder, it is
   used and the image's **stored** `meta.reference`/`meta.platform` drive the
   digest/policy check (a bare folder name is not a valid registry reference, so
   `skopeo inspect` must run against the stored URI). Otherwise `X` is a URI and
   is resolved exactly as before (`_sanitize_ref(X)`). So `run --oci-image
   myagent` reuses the image pulled via `image pull --name=myagent`, while
   `run --oci-image docker://alpine:3.19` still resolves to `alpine_3_19`. The
   named image is **not** reused if you pass its *URI* (which sanitizes to a
   different folder) — passing the name is what reuses it. Implemented by the
   shared `_resolve_image_target` helper (see below), so it is not a boundary.
   (Two copies of the same URI can coexist if one is pulled under a `--name` —
   the `--name` copy and the URI-inferred copy are distinct folders.)

3. **`rm` checks the image name before URIs.** A folder name is matched first
   (exact folder), so `rm myagent` removes the folder even though `myagent` is a
   substring of a stored URI. Only if no folder matches is the argument treated
   as a URI (exact `meta.reference`, then sanitized-reference). This mirrors
   `run --oci-image`'s name-first resolution. Transport ambiguity
   (`alpine:3.19` vs `docker://alpine:3.19` sanitize identically) is handled by
   the sanitized-reference fallback. `list` shows the stored reference verbatim.

4. **`image pull --policy never` uses the cache and never updates.** If the image
   is already downloaded it is used as-is with no network contact; if it is not
   downloaded the command errors (you cannot download with `never`). This is the
   phase-1 `never` semantics, now exposed on the management command. It differs
   from `newer` (which *checks* the network for a newer digest) and from `always`
   (which *always* downloads).

5. **Policies are subcommand-local.** `image pull` accepts `{never, newer,
   always}`; phase 1 deliberately did **not** implement `always` for `oci` mounts
   (an unconditional re-pull on every run is wasteful). **Resolution:** the
   policies are parsed by the `image` subcommand and passed to the OCI module's
   pull path; `Mount.pull` stays `{never, newer}`. No config-schema change.

6. **Offline reuse is consistent across policies.** Both `newer` and `always`
   fall back to the cached image (with a warning) when the network is down and a
   copy exists; they error only when uncached. **Resolution:** the shared pull
   core sets `up_to_date=True` on an offline-with-cache hit for both; `always`
   differs only by skipping the online digest short-circuit. Documented.

7. **`--name` must be filesystem-safe.** A name like `../evil` or `a/b` would
   escape the store. **Resolution:** `--name` is passed through the same
   fs-safety transform as `_sanitize_ref` (a new `_sanitize_name` helper that
   `_sanitize_ref` now delegates to after stripping the transport prefix).
   Collisions (two refs → same sanitized name) overwrite, matching phase 1.

8. **`rm` on an in-use image.** agent-nook runs sandboxes **synchronously**
   (`run` blocks until bwrap exits and unmounts), so no image is mounted while
   `image rm` runs. **Resolution: no in-use check needed.** Documented as why.

9. **Concurrency.** Two parallel `image pull --name=same` could race on one
   folder. The transient staging uses per-run uuid dirs (safe for *different*
   names), but same-name concurrent pulls are an edge case. **Resolution: out of
   scope** (podman has the same class of issue); a lock would be added only if
   parallel pulls become a real workflow.

10. **`list`/`rm`/`pull` mutate the shared global cache.** They operate on
    `$XDG_CACHE_HOME/agent-nook/oci`, the same store `run` reads from. **Resolution:**
    documented in the README — these are global cache-management commands, not
    per-config. Tests isolate via `XDG_CACHE_HOME` (as phase 1 does).

11. **CLI testability.** The argparser is currently built inline inside
    `main()`, so the `image` subcommand can't be unit-tested without the full
    CLI. **Resolution:** extract `_build_parser()` (minimal, no behavior change)
    so parsing can be unit-tested directly.

12. **No new dependencies / CI changes.** `image pull` reuses skopeo (already a
    required runtime binary, already installed in CI); `list`/`rm` need neither
    skopeo nor bwrap. `zstandard` is already a core dep. **Resolution: no
    `pyproject.toml` or `.github/workflows` changes** — a notable property of
    this phase.

## Module API additions (`sandbox/oci.py`)

New public functions (all accept an optional `cache_dir`, defaulting to
`$XDG_CACHE_HOME/agent-nook`, like the existing helpers; all unit-testable
against a tmp cache without skopeo/bwrap):

- `_resolve_image_target(cache: Path, target: str) -> tuple[str, Path, str | None]`
  Shared name-first resolution used by the `run --oci-image` and `image rm`
  paths. If `<cache>/oci/<target>` exists as a folder, returns
  `(stored_reference, that_folder, stored_platform)` — the stored `meta.reference`
  is the real URI (the folder name is not a valid registry reference, so the
  digest check must run against it); `stored_reference` falls back to `target`
  when the folder has no meta. Otherwise returns
  `(target, <cache>/oci/<sanitized-target>, None)` — the URI case.
- `pull_image(reference: str, *, name: str | None = None, policy: str = "newer",
  platform: str | None = None, cache_dir: str | None = None,
  reset: bool | None = None) -> PullResult`
  Resolves the target folder (`name` if given, else `_sanitize_ref(reference)`),
  applies the pull policy (`never`/`newer`/`always`) via the shared core,
  records `meta.json`, and returns a `PullResult(image_dir, reference, digest,
  action)` where `action` is `"pulled"` or `"up-to-date"`. Raises `OCIError` on
  an invalid policy, or on offline-with-uncached.
- `list_images(cache_dir: str | None = None) -> list[ImageRecord]`
  Scans `<cache>/oci/*/meta.json`, returns `ImageRecord(name, reference,
  digest, platform, updated_at)` sorted by `name`. Orphan folders get
  `reference=None`. Missing cache → `[]`.
- `remove_image(cache_dir: str | None = None, name: str) -> Path | None`
  Resolves the target folder (3-tier: exact folder → exact reference →
  sanitized reference) and removes it; returns the removed `Path`, or `None` if
  not found.

New dataclasses: `ImageRecord` (frozen; the `list` row) and `PullResult` (frozen;
the `pull` outcome).

**Refactor for DRY (no behavior change):** extract the policy-aware pull logic
out of `materialize()` into `_materialize_core(reference, image_dir, *, policy,
platform, reset) -> bool` (returns whether a pull+extract happened; handles
`never`/`newer`/`always`). `materialize()` becomes a thin Mount-facing wrapper:
resolve `(reference, image_dir, platform) = _resolve_image_target(cache,
mount.image)`, resolve `policy`/`reset`, call the core, return
`(str(lower), str(upper), str(work))`. `pull_image()` calls the same core (with
an explicit reference + folder). This keeps the digest-resolution /
offline-fallback / discard-upper logic in exactly one place. Existing
`materialize` tests keep passing (same external behavior; they already
monkeypatch `_pull_to_layout` / `extract_merged` / `_pull_and_extract` /
`subprocess.run`).

`_sanitize_ref` is refactored to delegate the fs-safety body to a new
`_sanitize_name(name)` (after stripping the transport prefix), so `--name`
reuses the exact same transform.

## CLI wiring (`__main__.py`)

- Extract `_build_parser() -> argparse.ArgumentParser` (move the current inline
  builder into it; `main()` calls it). No behavior change.
- Add an `image` subparser with a nested `{pull, list, rm}` subparser
  (`dest="image_command"`):
  - `pull`: positional `OCI_URI`, `--policy {never,newer,always}` (default
    `newer`), `--name IMAGE_NAME`.
  - `list`: no args.
  - `rm`: positional `IMAGE_NAME`.
- `_dispatch_command`: add `elif subcommand == "image": return _cmd_image(args)`.
- `_cmd_image(args)`: dispatch to `_cmd_image_pull` / `_cmd_image_list` /
  `_cmd_image_rm`. With no subcommand, print the `image` help.
- Handlers import `agent_nook.sandbox.oci` lazily (like existing handlers import
  `ConfigLoader` lazily) and report via `logging.getLogger("agent_nook")`
  (`.info` for results, `.error` + return 1 for failures), matching
  `_cmd_status` / `_cmd_list`.

## Config schema

**No change.** The `image` subcommand is a CLI management command, not a mount.
`Mount.pull` stays `{never, newer}` (the run path keeps its two-phase-1 policy
meanings); `pull_image` accepts `{never, newer, always}` parsed by the `image`
subcommand — all three are subcommand-local. `config/sandbox.yaml` needs no edit
(the `image` subcommand is documented in the README, like the other subcommands).

## Tests

Unit (no skopeo/bwrap; monkeypatch `subprocess.run` + the pull/extract steps;
tmp cache dir):

- `tests/sandbox/test_oci.py`:
  - `_sanitize_name` / `_sanitize_ref` refactor unchanged.
  - `pull_image`: `newer` up-to-date (no pull; monkeypatch pull/extract to
    assert-not-called) + action `up-to-date`; `newer` digest-changed → pulls;
    `newer` uncached → pulls; `always` → always pulls even when up-to-date;
    `never` cached → up-to-date with no network contact; `never` uncached →
    `OCIError`; offline+cached (newer/always) → reuse (warn); offline+uncached →
    `OCIError`; invalid policy → `OCIError`; `--name` uses that folder and
    stores `meta.reference`; pulls record `meta.reference == reference`.
  - `list_images`: sorted records with reference/digest/platform/updated_at;
    orphan folder → `reference=None`; missing cache → `[]`.
  - `remove_image`: by exact folder, by reference, by sanitized reference, and
    `None` when absent; **name is resolved before URIs** (a folder match wins
    over a stored reference).
  - One test asserting `pull_image` and `materialize` share the digest flow
    (the extracted core), guarding the refactor.
  - `_resolve_image_target`: existing folder → (stored reference, folder,
    platform); non-folder URI → (URI, sanitized folder, None).
- `tests/test_cli_image.py` (new): `_build_parser().parse_args(...)` for
  `image list`, `image pull --policy never --name myimg docker://alpine:3.19`
  (uri/policy/name), `image rm alpine_3_19`, and `image` with no subcommand
  (`image_command is None`).

Integration (installed binary via the shared `test_sandbox_run` fixture,
isolated `XDG_CACHE_HOME`; marked `integration`):

- `tests/integration/test_image_cli.py` (new):
  - `image list` on an empty cache → "no images" (no skopeo/bwrap needed).
  - `image rm` on a non-existent image → non-zero exit.
  - `image pull docker://alpine:3.19` (guarded by `shutil.which("skopeo")` +
    network, like `test_oci_e2e.py`) → then `image list` shows
    `alpine_3_19`; then `image rm alpine_3_19` → `image list` is empty again.
  - `image rm` by stored reference (from `list`) removes the same image.

## README update (advertise the image capability)

Phase 2 implements the feature; the README must be updated to reflect it,
because several current statements about images are now **outdated** and
undersell a major capability. The headline message to convey: **agent-nook can
run a sandbox against the host system image (no download required) *or* against
a standard OCI image** (`docker://`, `oci:`, `file:`) — both are first-class
root options, and OCI images are a major feature, not an afterthought.

Outdated / to-be-updated statements in `README.md`:

- **Intro, "Unlike full container systems" list** (`# No dedicated image
  required — sandbox starts from the host filesystem`): frames the host FS as
  the *only* root and implies agent-nook has no image support. Reframe to list
  both as options — host filesystem (zero setup, no download) and OCI image
  (self-contained, reproducible root).
- **Design Decisions table** (`| Images | Optional | Keep it simple; the
  sandbox can use host filesystem, or, if desired, also a custom image |`):
  vague and undersells the feature. Replace with a statement that agent-nook
  roots the sandbox on the host image or any standard OCI image.
- **CLI options table** (`--oci-image` / `--pull` rows) and the **OCI config
  example section**: accurate on the mechanics, but do not mention the new
  `image pull/list/rm` management subcommand or the host-vs-OCI dual framing.
  Add a short `image` subcommand note and the dual-capability framing.

The OCI mechanics section (how the image is materialized, the cache layout,
`pull`/`persist`/`reset`, skopeo as a required system binary) is already
correct and stays; the update is additive (the `image` subcommand + the
host-vs-OCI framing), not a rewrite.

## Phases (checkpoint = `./run_tests.sh` + `ruff check src/ --fix` + `ruff format src/`)

### Phase 1 — oci.py API + DRY refactor [CHECKPOINT]
- Refactor `_sanitize_ref` → `_sanitize_name` (shared fs-safety body).
- Add `_resolve_image_target(...)` (name-first resolution).
- Extract `_materialize_core(...)`; wire `materialize()` to resolve
  `(reference, image_dir, platform)` via `_resolve_image_target` before calling
  the core (this is what makes `run --oci-image <name>` reuse a named image by
  rewriting the folder name to its stored URI for the digest check).
- Add `pull_image` (policy `never`/`newer`/`always`), `list_images`,
  `remove_image` (name-first); `ImageRecord` / `PullResult`.
- Tests in `tests/sandbox/test_oci.py`.

### Phase 2 — CLI `image` subcommand [CHECKPOINT]
- Extract `_build_parser()`.
- Add `image` subparser (`pull`/`list`/`rm`) + `_dispatch_command` +
  `_cmd_image[_pull|_list|_rm]`.
- Parsing unit tests (`tests/test_cli_image.py`).

### Phase 3 — Docs + e2e + verify [FINAL]
- README: an "Image management" section (`pull`/`list`/`rm` with examples) and a
  note that these operate on the shared cache `run --oci-image` uses.
- README: update the now-outdated image statements (see "README update" above):
  advertise the dual root — host system image (no download) *or* a standard OCI
  image — in the intro and the Design Decisions table, and add the `image`
  subcommand note to the CLI-options / OCI sections.
- Integration tests (`tests/integration/test_image_cli.py`).
- CI: **no changes** (skopeo already installed; zstandard already a core dep).
- Full suite + `ruff check src/ --fix` + `ruff format src/`.

## Files touched

- New: `plans/PLAN_oci_image_part2.md`, `tests/test_cli_image.py`,
  `tests/integration/test_image_cli.py`.
- Changed: `src/agent_nook/sandbox/oci.py` (API additions + `_resolve_image_target`
  + `materialize` name-first wiring + `_materialize_core` + `_sanitize_name`),
  `src/agent_nook/__main__.py` (`_build_parser` extraction + `image` subcommand
  + handlers), `tests/sandbox/test_oci.py` (new coverage), `README.md`
  (image-management section + update the outdated host-FS-only image statements
  to advertise the host-image-or-OCI-image dual root; see "README update").
- **Unchanged:** `config/config.py`, `config/loader.py`, `config/sandbox.yaml`
  (no schema change), `pyproject.toml`, `.github/workflows/tests.yml` (no new
  deps).

## Notes / assumptions

- `image pull` accepts any skopeo transport (`docker://`, `oci:`, `file:`),
  reusing `_skopeo_source` — consistent with phase 1. The primary use is
  `docker://` registry pulls.
- `newer` is the default `--policy` (idempotent; never wastes a download when
  already current). `always` forces a re-download (podman `--pull=always`);
  `never` never contacts the network and never updates (podman `--pull=never`),
  erroring if the image is uncached.
- No interactive confirmation on `rm`; prints the removed image, errors if
  absent.
- The `image` store and the `run --oci-image` store are the **same** directory
  tree; `image pull` populates what `run` reads. `run --oci-image X` reuses the
  image when `X` is its stored name (via `_resolve_image_target`); passing the
  image's *URI* instead resolves to a fresh URI-inferred folder (which can coexist
  with a `--name` copy of the same URI — see problem 2). `image pull`/`image rm`
  follow the same name-first resolution.
