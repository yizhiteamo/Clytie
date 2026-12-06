#!/bin/sh
cd "$(dirname "$0")/.." || exit 1
export PYTHONUTF8=1
if [ -x .venv/bin/python ]; then
    exec .venv/bin/python -m clytie webui open
fi
exec python3 -m clytie webui open
