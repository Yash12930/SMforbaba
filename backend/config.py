"""Runtime configuration, read from environment / .env."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

# Where state lives (Kite login, watchlists, paper orders, algos). Point it
# somewhere else, e.g. DATA_DIR=data-test, to run a second (test) server
# without touching your real files. Relative paths are taken from the project root.
_data = os.getenv("DATA_DIR", "").strip()
DATA_DIR = (ROOT / _data) if _data else ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
FRONTEND_DIR = ROOT / "frontend"


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _flag(name: str, default: bool) -> bool:
    v = _env(name)
    if not v:
        return default
    return v.lower() in ("1", "true", "yes", "on")


# Which feed drives quotes, candles and the option chain: kite | mock
DATA_PROVIDER = _env("DATA_PROVIDER", "kite").lower()
# Where orders go: paper (simulated, default) | kite
BROKER = _env("BROKER", "paper").lower()
# Live order placement must be switched on explicitly, even when BROKER is a real broker.
ALLOW_LIVE_ORDERS = _flag("ALLOW_LIVE_ORDERS", False)

HOST = _env("HOST", "127.0.0.1")
PORT = int(_env("PORT", "8000"))
PUBLIC_URL = _env("PUBLIC_URL", f"http://{HOST}:{PORT}")
# A paper-trading desk on a second port of the same server: same login, prices and watchlists, but its own
# simulated orders, positions and algos. Only when BROKER isn't paper already. 0 turns it off.
PAPER_PORT = int(_env("PAPER_PORT", "8001") or 0)

# Zerodha Kite Connect
KITE_API_KEY = _env("KITE_API_KEY")
KITE_API_SECRET = _env("KITE_API_SECRET")
KITE_ACCESS_TOKEN = _env("KITE_ACCESS_TOKEN")  # optional: paste a token generated elsewhere
# Talk to Kite over IPv4 only, so orders come from the static IPv4 you whitelisted (see providers/kite.py)
KITE_IPV4_ONLY = _flag("KITE_IPV4_ONLY", True)
# API MARKET orders become Kite LIMIT orders at LTP ± a protection %. quote: wide enough to reach the best
# offer / bid (fills at once) | auto: Kite's own band (can sit unfilled on cheap options)
MARKET_PROTECTION = _env("MARKET_PROTECTION", "quote").lower()
# quote: the most that protection reaches past LTP, % of LTP (at least 5 ticks). A wider spread is not chased:
# the order may then rest as a limit
MARKET_PROTECTION_MAX = float(_env("MARKET_PROTECTION_MAX", "20"))

# Exchange freeze quantity: the most units one F&O order may carry, per underlying. A bigger order is sent as
# several orders (slices) of at most this many units, each a whole number of lots.
# Defaults: NSE index limits from Dec 01, 2026 (Zerodha bulletin of Nov 30, 2026, citing NSE circular
# FAOP77683); BSE SENSEX / BANKEX from Zerodha's Nov 03, 2025 bulletin, SENSEX50 from share.market's support
# page. They are revised often: FREEZE_QTY in .env overrides these per underlying (NAME=units, comma
# separated; 0 turns slicing off for it). Underlyings not listed are never sliced.
FREEZE_QTY_DEFAULT = {"NIFTY": 1755, "BANKNIFTY": 600, "FINNIFTY": 1200, "MIDCPNIFTY": 2760, "NIFTYNXT50": 600,
                      "SENSEX": 1000, "BANKEX": 900, "SENSEX50": 1800}


def _freeze() -> dict[str, int]:
    out = dict(FREEZE_QTY_DEFAULT)
    for part in _env("FREEZE_QTY").split(","):
        name, _, n = part.partition("=")
        if not part.strip():
            continue
        try:
            out[name.strip().upper()] = int(n)
        except ValueError:
            raise SystemExit(f"FREEZE_QTY: '{part.strip()}' is not NAME=units")
    return {k: v for k, v in out.items() if v > 0}


FREEZE_QTY = _freeze()

# Greeks
RISK_FREE_RATE = float(_env("RISK_FREE_RATE", "0.055"))  # discounting only: options are priced off the market forward
OPTION_CHAIN_STRIKES = int(_env("OPTION_CHAIN_STRIKES", "20"))  # strikes each side of ATM

# Algos: seconds between checks of entry / exit rules
ALGO_INTERVAL = float(_env("ALGO_INTERVAL", "1"))
# Movers scanner: seconds between price samples, and the longest look-back window kept
SCAN_INTERVAL = float(_env("SCAN_INTERVAL", "10"))
SCAN_MAX_MINUTES = int(_env("SCAN_MAX_MINUTES", "60"))

# Seconds a notification stays on the page (algo alerts and desktop ones too). 0: until it is clicked
NOTIFY_SECONDS = min(max(0.0, float(_env("NOTIFY_SECONDS") or 7)), 86400.0)

UNDERLYING = "NIFTY"
