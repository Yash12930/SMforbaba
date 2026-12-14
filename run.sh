#!/usr/bin/env bash
# Start the terminal using the project's virtualenv (creates it on first run).
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
  .venv/bin/python -m pip install --upgrade pip
  .venv/bin/python -m pip install -r requirements.txt
fi
[ -f .env ] || { cp .env.example .env; echo "Created .env from .env.example - add your API keys."; }
exec .venv/bin/python -m backend
