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
#   ./run_tests.sh --unit-only           # run only the unit phase (tests/)
#   ./run_tests.sh --integration-only    # run only the integration phase
#                                        # (tests/integration)
#   ./run_tests.sh -- <pytest-args>      # narrow the active phase(s):
#                                        # <pytest-args> are appended after each
#                                        # phase's own "<root> -q -m <marker>
#                                        # -n auto"
#   ./run_tests.sh --target <pytest-args># run <pytest-args> exactly, once
#                                        # (e.g. a single test:
#                                        #  ./run_tests.sh --target tests/foo.py::t -v)
#
# The phase roots and markers are owned by this script; narrow within a phase
# with -k/-m/-p/-v. A -n/--numprocesses in <pytest-args> replaces the default
# -n auto instead of duplicating it. --target bypasses the phase structure and
# cannot be combined with a phase selector.

run_unit=1
run_integration=1
narrow=1
passthrough=()
has_selector=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --unit-only)
      run_integration=0
      has_selector=1
      shift
      ;;
    --integration-only)
      run_unit=0
      has_selector=1
      shift
      ;;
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
      echo "run_tests.sh: unknown option '$1' (use --unit-only, --integration-only, -- <pytest-args> or --target <pytest-args>)" >&2
      exit 2
      ;;
  esac
done

# --target runs a single explicit target and bypasses the phase structure, so
# it cannot meaningfully combine with a phase selector.
if [[ $narrow -eq 0 && $has_selector -eq 1 ]]; then
  echo "run_tests.sh: --target cannot be combined with --unit-only / --integration-only" >&2
  exit 2
fi

# A run where both phases are excluded would do nothing; fail loudly instead.
if [[ $run_unit -eq 0 && $run_integration -eq 0 ]]; then
  echo "run_tests.sh: --unit-only and --integration-only are mutually exclusive; no phase would run" >&2
  exit 2
fi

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
  if [[ $run_unit -eq 1 ]]; then
    run_phase "tests/" "not integration"
  fi

  # Phase 2: integration tests are bwrap-heavy but parallel-safe: each test's
  # writable dirs (tmp_path) and its XDG_RUNTIME_DIR are independent, and the
  # wheel + pipx env are built and installed exactly once (lock-guarded) in
  # $AGENT_NOOK_SHARED_BUILD, then shared read-only. Parallelize them too.
  if [[ $run_integration -eq 1 ]]; then
    run_phase "tests/integration" "integration"
  fi
else
  # --target: run the given args exactly (no phase roots/markers injected).
  python3 -m pytest "${passthrough[@]}"
fi
