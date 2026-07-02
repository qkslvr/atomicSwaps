"""
Transform a raw Bebop /v2/trades result entry into a normalized row.

Returns None when the trade is not a clean 1:1 cross between an {ETH|BTC}
asset and USDC (e.g. multi-token trades, non-target tokens).

Bebop response shape (per result):
  {
    "chain_id": 8453,
    "txHash": "0x...",
    "status": "Success",
    "type": "...",
    "taker": "0x...",
    "receiver": "0x...",
    "sellTokens": { "<addr>": {"amount": "<raw>", "amountUsd": <float>} },
    "buyTokens":  { "<addr>": {"amount": "<raw>", "amountUsd": <float>} },
    "volumeUsd": <float>,
    "gasFeeUsd": <float>,
    "timestamp": "2024-01-24 10:50:36Z",
    "route": "PMM" | "JAM" | "PREDICTION",
    "gasless": bool,
    "partnerFeeBps": "<str|null>"
  }
metadata.tokens[chain_id?][addr] carries {name, symbol, decimals,...}.
The history metadata keys tokens by address; we pass a flat addr->meta map in.
"""

from decimal import Decimal, getcontext
from datetime import datetime, timezone

from config import classify_symbol, chain_name, TARGET_PAIRS

getcontext().prec = 50


def _parse_ts(ts_str):
    """'2024-01-24 10:50:36Z' or with millis -> (datetime, ns int)."""
    s = ts_str.strip().rstrip("Z")
    fmt = "%Y-%m-%d %H:%M:%S.%f" if "." in s else "%Y-%m-%d %H:%M:%S"
    dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
    ns = int(dt.timestamp() * 1_000_000_000)
    return dt, ns


def _scaled(raw_amount, decimals):
    if raw_amount is None:
        return None
    return Decimal(str(raw_amount)) / (Decimal(10) ** int(decimals))


def normalize_trade(t, token_meta):
    """
    token_meta: dict addr(lower) -> {"symbol":.., "decimals":..}
    Returns a row dict ready for db.upsert_trades, or None to skip.
    """
    sell = t.get("sellTokens") or {}
    buy = t.get("buyTokens") or {}

    # Only handle clean 1:1 swaps.
    if len(sell) != 1 or len(buy) != 1:
        return None

    sell_addr = next(iter(sell)).lower()
    buy_addr = next(iter(buy)).lower()

    # Classify by Bebop's metadata symbol (chain-agnostic).
    sell_group = classify_symbol((token_meta.get(sell_addr) or {}).get("symbol"))
    buy_group = classify_symbol((token_meta.get(buy_addr) or {}).get("symbol"))
    if sell_group is None or buy_group is None:
        return None

    if frozenset({sell_group, buy_group}) not in TARGET_PAIRS:
        return None

    # Identify base ({ETH|BTC}) vs quote (USDC) leg, and the side.
    if sell_group == "USDC":
        # taker sold USDC -> bought the base asset -> BUY
        side = "BUY"
        quote_addr, base_addr = sell_addr, buy_addr
        base_group = buy_group
        quote_leg, base_leg = sell[next(iter(sell))], buy[next(iter(buy))]
    else:
        # taker sold base asset -> received USDC -> SELL
        side = "SELL"
        base_addr, quote_addr = sell_addr, buy_addr
        base_group = sell_group
        base_leg, quote_leg = sell[next(iter(sell))], buy[next(iter(buy))]

    bm = token_meta.get(base_addr, {})
    qm = token_meta.get(quote_addr, {})
    base_dec = bm.get("decimals", 18)
    quote_dec = qm.get("decimals", 6)

    base_amount = _scaled(base_leg.get("amount"), base_dec)
    quote_amount = _scaled(quote_leg.get("amount"), quote_dec)
    if not base_amount or base_amount == 0 or quote_amount is None:
        return None

    price = quote_amount / base_amount

    dt, ns = _parse_ts(t["timestamp"])

    return {
        "tx_hash": t["txHash"],
        "chain_id": t["chain_id"],
        "chain": chain_name(t["chain_id"]),
        "ts": dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
        "ts_ns": ns,
        "route": t.get("route"),
        "status": t.get("status"),
        "gasless": 1 if t.get("gasless") else 0,
        "taker": t.get("taker"),
        "receiver": t.get("receiver"),
        "side": side,
        "pair": f"{base_group}/USDC",
        "base_group": base_group,
        "base_token": base_addr,
        "base_symbol": bm.get("symbol"),
        "base_amount": str(base_amount),
        "base_amount_usd": base_leg.get("amountUsd"),
        "quote_token": quote_addr,
        "quote_symbol": qm.get("symbol"),
        "quote_amount": str(quote_amount),
        "quote_amount_usd": quote_leg.get("amountUsd"),
        "price": str(price),
        "volume_usd": t.get("volumeUsd"),
        "gas_fee_usd": t.get("gasFeeUsd"),
        "partner_fee_bps": t.get("partnerFeeBps"),
    }
