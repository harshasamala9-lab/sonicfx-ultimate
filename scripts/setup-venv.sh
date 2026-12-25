#!/usr/bin/env bash
# SonicFX Ultimate — locked developer environment (no sudo required).
set -euo pipefail

if ! command -v uv >/dev/null 2>&1; then
    echo "Install uv first: https://docs.astral.sh/uv/getting-started/installation/" >&2
    exit 1
fi

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
export UV_PROJECT_ENVIRONMENT="${SONICFX_VENV:-${UV_PROJECT_ENVIRONMENT:-.venv}}"
uv sync --locked --extra dev --inexact
audit_dir="${XDG_STATE_HOME:-$HOME/.local/state}/sonicfx"
mkdir -p "$audit_dir"
uv run --no-sync sonicfx-check --json "$audit_dir/environment.json"
