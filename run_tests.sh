#!/bin/bash

# This is convenient, as it allows not to install the package to run the
# test suite and might also remind the AI how to do it

export PYTHONPATH=$PYTHONPATH:$(pwd)/src

# The autouse ``xdg_config_dir`` session fixture (tests/conftest.py) gives
# every test and every pytest-xdist worker a writable XDG state (config,
# state and runtime dirs), so unit tests that redirect child output to the
# log do not hit the read-only real ~/.local path, and parallel track-socket
# runs never share a socket base. No manual XDG_* setup is needed here.

# Shared build/install tree, created fresh per run and removed on exit.
# The integration fixtures build the wheel + install pipx ONCE here (guarded
# by an fcntl lock) and every xdist worker reuses that read-only result, so
# there is no per-worker duplicate build and no shared-dir race. All
# pipx/wheel work stays inside this throwaway tree (never the real ~/.local).
export AGENT_NOOK_SHARED_BUILD="$(mktemp -d "${TMPDIR:-/tmp}/agent-nook-tests.XXXXXX")"
trap 'rm -rf "$AGENT_NOOK_SHARED_BUILD"' EXIT

# Usage:
#   ./run_tests.sh                       # both phases, exactly as before (this
#                                        # is the canonical test and CI runs it)
#   ./run_tests.sh -- <pytest-args>      # narrow both phases: <pytest-args> are
#                                        # appended after each phase's
#                                        # "<root> -q -m <marker> -n auto"
#   ./run_tests.sh --target <pytest-args># run <pytest-args> exactly, once
#                                        # (e.g. a single test:
#                                        #  ./run_tests.sh --target tests/foo.py::t -v)
#
# The phase roots and markers are owned by this script; narrow within a phase
# with -k/-m/-p/-v. A -n/--numprocesses in <pytest-args> replaces the default
# -n auto instead of duplicating it.

narrow=1
passthrough=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --)
      shift
      passthrough+=("$@")
      narrow=1
      break
      ;;
    --target)
      shift
      passthrough+=("$@")
      narrow=0
      break
      ;;
    *)
      echo "run_tests.sh: unknown option '$1' (use -- <pytest-args> or --target <pytest-args>)" >&2
      exit 2
      ;;
  esac
done

# Only inject the default -n auto if the passthrough does not already set one,
# so a user's -n/--numprocesses is never shadowed by a duplicate flag.
inject_numprocs=1
for arg in "${passthrough[@]}"; do
  case "$arg" in
    -n*|--numprocesses) inject_numprocs=0 ;;
  esac
done

run_phase() {
  # $1 = collection root, $2 = marker expression; appends "${passthrough[@]}"
  # after the phase's own "<root> -q -m <marker>[-n auto]".
  local root="$1" marker="$2"
  local cmd=(python3 -m pytest "$root" -q -m "$marker")
  [[ $inject_numprocs -eq 1 ]] && cmd+=(-n auto)
  cmd+=("${passthrough[@]}")
  "${cmd[@]}"
}

# Phase 1: the ~460 unit tests are isolated (tmp_path/monkeypatch, pid-based
# socket names, ephemeral ports, per-process logger) and safe under
# pytest-xdist. Parallelize them; xdist scales them ~3x.
if [[ $narrow -eq 1 ]]; then
  run_phase "tests/" "not integration"

  # Phase 2: integration tests are bwrap-heavy but parallel-safe: each test's
  # writable dirs (tmp_path) and its XDG_RUNTIME_DIR are independent, and the
  # wheel + pipx env are built and installed exactly once (lock-guarded) in
  # $AGENT_NOOK_SHARED_BUILD, then shared read-only. Parallelize them too.
  run_phase "tests/integration" "integration"
else
  # --target: run the given args exactly (no phase roots/markers injected).
  python3 -m pytest "${passthrough[@]}"
fi
