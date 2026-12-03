#!/bin/sh
# Start the local dashboard on macOS/Linux using the project's environment.
set -eu
repo_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$repo_dir"
if [ ! -x .venv/bin/python ]; then
    echo 'Create .venv and install requirements-annas-experimental.txt first.' >&2
    exit 1
fi
exec .venv/bin/python -m pipeline.webui --open "$@"
