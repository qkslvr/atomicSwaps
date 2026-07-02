"""
Configuration for the Bebop trade-history fetcher + Neon-backed API.

Ported from the local-MySQL version to Neon Postgres. The only connection
string we need is DATABASE_URL (Neon, sslmode=require). Secrets are read from
the environment so nothing sensitive is committed:

    DATABASE_URL   postgresql://USER:PASS@HOST/db?sslmode=require   (required)
    DUNE_KEY       Dune Analytics API key (fetch_wallets_dune.py only)
    DUNE_QUERY_ID  optional saved Dune query id
    BEBOP_SOURCE / BEBOP_SOURCE_AUTH  optional partner-flow auth

Base chain only (chain_id 8453). We collect platform-wide flow and keep only
trades where BOTH sides belong to our target asset groups (ETH-family,
BTC-family, USDC) and the pair is a cross between {ETH|BTC} and {USDC}.
"""

import os

# Auto-load a local .env if present (python-dotenv). This is what makes a plain
# `.env` file in the project root work without exporting the vars by hand. It's
# optional — if the package isn't installed or there's no .env, real environment
# variables (systemd EnvironmentFile, `export`, Vercel settings) still win.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# ---------------------------------------------------------------------------
# Postgres — a single DSN. Passed straight to psycopg2.connect().
# Never hardcode the password here; put it in .env (git-ignored) or export it.
#   self-host:  postgresql://user:pass@127.0.0.1:5432/atomicswaps
# ---------------------------------------------------------------------------
DATABASE_URL = os.environ.get("DATABASE_URL", "")

# ---------------------------------------------------------------------------
# Bebop API
# ---------------------------------------------------------------------------
BASE_URL = "https://api.bebop.xyz/history/v2/trades"
CHAIN_ID = 8453  # Base

# Bebop's /v2/trades primarily filters by wallet_address or source.
SOURCE = os.environ.get("BEBOP_SOURCE") or None
SOURCE_AUTH = os.environ.get("BEBOP_SOURCE_AUTH") or None

# Dune Analytics (fetch_wallets_dune.py -> wallets.txt)
DUNE_KEY = os.environ.get("DUNE_KEY", "")
_dqid = os.environ.get("DUNE_QUERY_ID", "")
DUNE_QUERY_ID = int(_dqid) if _dqid.strip().isdigit() else None

# Per-chain page size (max entries per request; 500 is the documented cap).
PAGE_SIZE = 500
# Delay between paged requests (seconds). 0 = no throttle (rely on retry/backoff).
REQUEST_DELAY = 0.0
MAX_RETRIES = 5
RETRY_BACKOFF = 2.0  # seconds, exponential
# How far back to fetch on a full run (days).
LOOKBACK_DAYS = 30

# ---------------------------------------------------------------------------
# Token universe on Base (all lowercase)
# ---------------------------------------------------------------------------
NATIVE_ETH = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"

ETH_TOKENS = {
    NATIVE_ETH,                                     # native ETH placeholder
    "0x4200000000000000000000000000000000000006",  # WETH (Base)
    "0xc1cba3fcea344f92d9239c08c0568f6f2f0ee452",  # wstETH (Base)
}
BTC_TOKENS = {
    "0x0555e30da8f98308edb960aa94c0db47230d2b9c",  # WBTC (Base)
    "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf",  # cbBTC (Base)
}
USDC_TOKENS = {
    "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",  # USDC (native, Base)
}


def _build_group_map():
    m = {}
    for a in ETH_TOKENS:
        m[a.lower()] = "ETH"
    for a in BTC_TOKENS:
        m[a.lower()] = "BTC"
    for a in USDC_TOKENS:
        m[a.lower()] = "USDC"
    return m


ASSET_GROUP = _build_group_map()  # address(lower) -> "ETH" | "BTC" | "USDC"

# ---------------------------------------------------------------------------
# Multi-chain classification (symbol-based, chain-agnostic)
# ---------------------------------------------------------------------------
SYMBOL_GROUP = {
    "ETH": "ETH", "WETH": "ETH", "WSTETH": "ETH",
    "WBTC": "BTC", "CBBTC": "BTC",
    "USDC": "USDC", "USDBC": "USDC",
}


def classify_symbol(symbol):
    """Map a token symbol to 'ETH' | 'BTC' | 'USDC', or None if not a target."""
    return SYMBOL_GROUP.get((symbol or "").upper())


CHAIN_NAMES = {
    1: "ethereum", 10: "optimism", 56: "bsc", 100: "gnosis", 130: "unichain",
    137: "polygon", 146: "sonic", 324: "zksync", 5000: "mantle", 8453: "base",
    34443: "mode", 42161: "arbitrum", 43114: "avalanche", 59144: "linea",
    80094: "berachain", 81457: "blast", 167000: "taiko", 534352: "scroll",
}


def chain_name(chain_id):
    return CHAIN_NAMES.get(chain_id, f"chain-{chain_id}")


TARGET_PAIRS = {
    frozenset({"ETH", "USDC"}),
    frozenset({"BTC", "USDC"}),
}

# Chains the hedge model spans (Base drains, Ethereum builds). Used by the API.
CHAINS = ("base", "ethereum")
