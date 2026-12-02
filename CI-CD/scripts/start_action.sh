#!/usr/bin/env bash
#
# start_action.sh - ENTRYPOINT for the RESOLVE container (see ART-001).
#
# An image can have only one entrypoint, so this script runs the action
# script that matches the requested action name. Action names mirror the
# RESOLVE subcommands (`resolve <subcommand>`).
#
# Which action to run is taken from, in order:
#   1. The first argument  (GitHub: `"$IMAGE" <action>` in action.yml)
#   2. $RESOLVE_ACTION     (GitLab, Jenkins or local runs)
#
# The script is found by name, so adding an action needs no change here:
#   action name  input-synthesis-setup
#   script       $SCRIPTS_DIR/input_synthesis_setup.py
# Only plain names (lowercase letters, digits, "-") are accepted, and the
# shared helper modules can't be run, so a workflow input can never point the
# container at an arbitrary file.
#
# Exit codes:
#   0  the action script succeeded
#   2  no action, or an invalid action name, was requested
#   3  no script for that action exists in this image
#   4  the action could not drop root privileges (ART-004 finding F-9)
#   *  any other code is passed through from the action script

set -euo pipefail

# Where the action scripts live inside the image.
SCRIPTS_DIR="${RESOLVE_SCRIPTS_DIR:-/app/actions}"
PYTHON="${RESOLVE_PYTHON:-python3}"

# Modules in SCRIPTS_DIR that action scripts import; they are not actions.
HELPER_MODULES=(ci_env logger)

# Unprivileged user the Dockerfile creates, and the HOME it gets (agent CLIs
# such as claude read and write their config under HOME).
RESOLVE_USER="${RESOLVE_USER:-resolve}"
RESOLVE_HOME="${RESOLVE_HOME:-/home/resolve}"

# The shared mount. Runners start the container with it as the working
# directory, so $PWD is the default and no platform variables are needed.
WORKDIR="${RESOLVE_WORKDIR:-$PWD}"

# Plain stderr messages. Platform-specific formatting is logger.py's job;
# this script only reports problems that happen before Python starts.
die() {
    local code="$1"
    shift
    echo "start_action.sh: $*" >&2
    exit "$code"
}

warn() {
    echo "start_action.sh: warning: $*" >&2
}

is_helper() {
    local module
    for module in "${HELPER_MODULES[@]}"; do
        [[ "$1" == "$module" ]] && return 0
    done
    return 1
}

# Usage, with the actions this image actually contains.
usage() {
    local file module
    {
        echo "Usage: start_action.sh <action> [args...]"
        echo "   or: RESOLVE_ACTION=<action> start_action.sh"
        echo
        echo "Actions in this image:"
        shopt -s nullglob
        for file in "$SCRIPTS_DIR"/*.py; do
            module="$(basename "$file" .py)"
            is_helper "$module" && continue
            echo "  ${module//_/-}"
        done
    } >&2
}

# GitLab's Docker executor starts the container with a shell to run the
# job's script. Pass those through untouched so GitLab jobs still work.
if [[ $# -gt 0 ]]; then
    case "$1" in
        sh | bash | /bin/sh | /bin/bash | /usr/bin/env)
            exec "$@"
            ;;
    esac
fi

# Work out which action was requested.
if [[ $# -gt 0 ]]; then
    action="$1"
    shift
else
    action="${RESOLVE_ACTION:-}"
fi

if [[ -z "$action" ]]; then
    usage
    die 2 "no action given"
fi

# Plain names only: no "/", ".", "_" or upper case, so the name can only ever
# select a script directly inside SCRIPTS_DIR.
if [[ ! "$action" =~ ^[a-z][a-z0-9-]*$ ]]; then
    usage
    die 2 "invalid action name '$action' (use lowercase letters, digits and '-')"
fi

module="${action//-/_}"
if is_helper "$module"; then
    usage
    die 2 "'$action' is a helper module, not an action"
fi

script_path="$SCRIPTS_DIR/$module.py"
if [[ ! -f "$script_path" ]]; then
    usage
    die 3 "no action '$action' in this image (expected $script_path)"
fi

# Already non-root (Dockerfile USER, or a runner that passes --user): run as
# we are. exec hands the exit code and stop signals straight to the script.
if [[ "$(id -u)" -ne 0 ]]; then
    exec "$PYTHON" "$script_path" "$@"
fi

# Root: drop privileges before running any action. GitHub requires Docker
# actions to start as root, but no action needs root, and the AI stages
# can't run as root at all (`claude --dangerously-skip-permissions`, F-9).
#
# Run as whoever owns the shared mount, so the action can write its outputs
# there and the files belong to the runner's user, not root, afterwards.
# If the mount is owned by root, fall back to the image's resolve user.
uid="$(stat -c %u "$WORKDIR")"
gid="$(stat -c %g "$WORKDIR")"
if [[ "$uid" -eq 0 ]]; then
    if ! id "$RESOLVE_USER" >/dev/null 2>&1; then
        die 4 "can't run '$action' as root, and user '$RESOLVE_USER' doesn't exist in this image"
    fi
    uid="$(id -u "$RESOLVE_USER")"
    gid="$(id -g "$RESOLVE_USER")"
    warn "$WORKDIR is owned by root; running as '$RESOLVE_USER', which may not be able to write outputs there"
fi

if ! command -v setpriv >/dev/null 2>&1; then
    die 4 "can't run '$action' as root, and setpriv (util-linux) isn't installed"
fi

# Agent CLIs need a HOME they can write to for their config.
mkdir -p "$RESOLVE_HOME"
chown "$uid:$gid" "$RESOLVE_HOME"
export HOME="$RESOLVE_HOME"

exec setpriv --reuid="$uid" --regid="$gid" --clear-groups -- \
    "$PYTHON" "$script_path" "$@"
