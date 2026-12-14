"""Runtime configuration, read from environment / .env."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)
FRONTEND_DIR = ROOT / "frontend"


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _flag(name: str, default: bool) -> bool:
    v = _env(name)
    if not v:
        return default
    return v.lower() in ("1", "true", "yes", "on")


# Which feed drives quotes, candles and the option chain: arrow | kite | mock
DATA_PROVIDER = _env("DATA_PROVIDER", "mock").lower()
# Where orders go: paper (simulated, default) | arrow | kite
BROKER = _env("BROKER", "paper").lower()
# Live order placement must be switched on explicitly, even when BROKER is a real broker.
ALLOW_LIVE_ORDERS = _flag("ALLOW_LIVE_ORDERS", False)

HOST = _env("HOST", "127.0.0.1")
PORT = int(_env("PORT", "8000"))
PUBLIC_URL = _env("PUBLIC_URL", f"http://{HOST}:{PORT}")

# Zerodha Kite Connect
KITE_API_KEY = _env("KITE_API_KEY")
KITE_API_SECRET = _env("KITE_API_SECRET")
KITE_ACCESS_TOKEN = _env("KITE_ACCESS_TOKEN")  # optional: paste a token generated elsewhere

# Arrow Trading
ARROW_APP_ID = _env("ARROW_APP_ID")
ARROW_APP_SECRET = _env("ARROW_APP_SECRET")
ARROW_ACCESS_TOKEN = _env("ARROW_ACCESS_TOKEN")  # optional
ARROW_USER_ID = _env("ARROW_USER_ID")            # optional: for TOTP auto-login
ARROW_PASSWORD = _env("ARROW_PASSWORD")
ARROW_TOTP_SECRET = _env("ARROW_TOTP_SECRET")
# Arrow sends prices as integers in paise (REST quotes, candles and the binary data stream).
# Flip these off if a live call shows rupees instead.
ARROW_REST_PAISE = _flag("ARROW_REST_PAISE", True)
ARROW_WS_PAISE = _flag("ARROW_WS_PAISE", True)

# Greeks
RISK_FREE_RATE = float(_env("RISK_FREE_RATE", "0.065"))
OPTION_CHAIN_STRIKES = int(_env("OPTION_CHAIN_STRIKES", "20"))  # strikes each side of ATM

UNDERLYING = "NIFTY"
