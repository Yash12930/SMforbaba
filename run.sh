#!/usr/bin/env bash
# Start the terminal using the project's virtualenv (creates it on first run).
# ./run.sh uses .env; ./run.sh father uses .env.father, for another account.
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
  .venv/bin/python -m pip install --upgrade pip
  .venv/bin/python -m pip install -r requirements.txt
fi
if [ -n "${1:-}" ]; then
  if [ ! -f ".env.$1" ]; then
    cp .env.example ".env.$1"
    echo "Created .env.$1. Fill in its API keys, PORT and PAPER_PORT, then run this again."
    exit
  fi
  exec .venv/bin/python -m backend "$1"
fi
[ -f .env ] || { cp .env.example .env; echo "Created .env from .env.example - add your API keys."; }
exec .venv/bin/python -m backend
