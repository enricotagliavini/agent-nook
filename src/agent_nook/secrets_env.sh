#!/bin/sh
# secrets_env — export sandbox secrets as environment variables, then exec.
#
# Standalone POSIX shell script (no external dependencies). Intended to run
# INSIDE the sandbox. agent-nook bind-mounts each secret value to
# /run/secrets/<name> and writes a manifest (secrets.env) mapping every
# env-exposed secret to its in-sandbox path. This wrapper reads that manifest,
# exports each variable, and then execs the target command.
#
# Using `exec` makes the sandboxed command a direct replacement of this
# process, so its exit code and the signals sent to the wrapper pass straight
# through.
#
# Usage:
#     secrets_env.sh COMMAND [ARGS...]
#
# The manifest is read from /run/agent_nook_secrets.env — the path
# agent-nook bind-mounts it to inside the sandbox. That path can be overridden
# with the AGENT_NOOK_SECRETS_MANIFEST environment variable (a test hook;
# agent-nook never sets it in production, where the fixed path is used).
#
# Exit codes:
#     0    the exec'd command exited 0 (a successful exec replaces this process,
#          so the command's exit code becomes this process's exit code)
#     1    the manifest could not be read, was malformed, referenced an
#          unreadable secret, or no command was given
#     127  the COMMAND could not be executed (e.g. not found on PATH)

# In-sandbox path agent-nook bind-mounts the manifest to inside the sandbox.
# It can be overridden with AGENT_NOOK_SECRETS_MANIFEST (a test hook;
# agent-nook never sets it in production, where the fixed path is used).
MANIFEST="${AGENT_NOOK_SECRETS_MANIFEST:-/run/agent_nook_secrets.env}"

# No command to run: fail before touching the manifest (matches
# secrets_env.py, which checks for a command first).
if [ "$#" -eq 0 ]; then
    printf 'secrets_env: error: no command to exec\n' >&2
    exit 1
fi

if [ ! -f "$MANIFEST" ]; then
    printf 'secrets_env: error: cannot read manifest %s: no such file\n' "$MANIFEST" >&2
    exit 1
fi

# Read the manifest line by line. Each non-empty line is ENV_VAR=<path>; export
# each variable with the exact bytes of the referenced secret file. The loop
# uses input redirection (not a pipe) so the exports and the final exec affect
# this process, never a discarded subshell.
while IFS= read -r line || [ -n "$line" ]; do
    # Skip blank lines (secrets_env.py does too).
    [ -z "$line" ] && continue

    name=${line%%=*}
    value_path=${line#*=}

    # A line with no '=' yields name == line (partition() would have failed).
    # A line like "=value" yields an empty name.
    if [ -z "$name" ] || [ "$name" = "$line" ]; then
        printf 'secrets_env: error: manifest %s: expected VAR=path, got %s\n' "$MANIFEST" "$line" >&2
        exit 1
    fi

    if [ ! -r "$value_path" ]; then
        printf 'secrets_env: error: cannot read secret %s referenced by %s\n' "$value_path" "$MANIFEST" >&2
        exit 1
    fi

    # Load the secret's exact bytes. Command substitution strips trailing
    # newlines, so append a sentinel character first: with a non-newline tail
    # there is nothing to strip, and removing the sentinel afterwards leaves
    # the bytes (including any trailing newlines) intact.
    value=$(cat "$value_path"; printf 'X')
    value=${value%X}

    export "$name"="$value"
done < "$MANIFEST"

# Replace this process with the real command. "$@" preserves every argument
# exactly (no shell re-parsing), so bwrap's argv list survives intact.
exec "$@"
