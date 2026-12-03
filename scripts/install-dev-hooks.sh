#!/bin/bash
# Compatibility entry point; installation and dispatcher preservation are Python.
# Installs the reviewed hook and helper into the common Git hooks directory.
set -euo pipefail

root="$(git rev-parse --show-toplevel)"
python_bin="$root/.venv/bin/python"
if [ ! -x "$python_bin" ]; then
    if ! python_bin="$(command -v python3)"; then
        echo "[install-dev-hooks] neither .venv/bin/python nor python3 is available." >&2
        exit 1
    fi
fi
exec "$python_bin" "$root/scripts/install_dev_hooks.py" "$@"
