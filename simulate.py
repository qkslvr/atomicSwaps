#!/usr/bin/env python3
"""
Server-side port of the Main-sim engine (static/hedge.js `simulate()`), run by
the daily cron after fetch_bebop. It reads all Base ETH/BTC trades from Postgres,
runs the two-chain min-floor bridging simulation with a fixed parameter set, and
writes the compact result (KPIs + per-asset table + inventory frames) to a
`sim_results` table. The thin HTTPS API then serves the latest row to Vercel.

This is a faithful line-for-line port of the browser engine so the hosted
numbers match the local tool exactly. Keep it in sync with hedge.js `simulate()`,
`seedMarks()`, and the default params from the reset button.

Run:
    DATABASE_URL=postgresql://... python simulate.py          # compute + store
    DATABASE_URL=postgresql://... python simulate.py --print   # compute + print, no write
"""

import argparse
import json
import sys

import db

ASSETS = ["ETH", "BTC", "USDC"]
MARK_ALPHA = 0.02
MINBRIDGE = 250

# Default parameter set (mirrors hedge.js resetBtn defaults). Fixed at cron time;
# the hosted Main-sim view is a report of these params.
DEFAULT_PARAMS = {
    "capital": 100000.0,
    "pUSDC": 50.0, "pETH": 25.0, "pBTC": 25.0,
    "minTrade": 1.0, "maxTrade": 2000.0,
    "feeBps": 2.0,
    "delayB2E": 0.5, "delayE2B": 5.0,
    "bridgeBps": 0.0, "bridgeFixed": 0.05,
    "min": {"ETH": 30.0, "BTC": 30.0, "USDC": 30.0},
}


def pct_of(P, a):
    return P["pUSDC"] if a == "USDC" else P["pETH"] if a == "ETH" else P["pBTC"]


def load_base_trades(conn):
    """Return VIEWE: base-chain ETH/BTC trades as tuples
    (ts, asset, side, base_amount, quote_amount), time-ascending — the exact
    columns the engine reads (t[0],t[2],t[3],t[4],t[5])."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT extract(epoch FROM ts)::bigint, base_group, side, "
            "       base_amount, quote_amount "
            "FROM trades "
            "WHERE chain = 'base' AND base_group IN ('ETH','BTC') "
            "  AND base_amount > 0 AND quote_amount > 0 "
            "ORDER BY ts ASC"
        )
        return [
            (int(ts), asset, side, float(bamt), float(qamt))
            for ts, asset, side, bamt, qamt in cur.fetchall()
        ]


def seed_marks(viewe):
    """Median price of the first 50 trades per asset -> initial marks
    (hedge.js seedMarks). Falls back to the JS defaults."""
    first = {"ETH": 2000.0, "BTC": 70000.0}
    for grp in ("ETH", "BTC"):
        a = []
        for ts, asset, side, bamt, qamt in viewe:
            if asset == grp and bamt > 0:
                a.append(qamt / bamt)
                if len(a) >= 50:
                    break
        if a:
            a.sort()
            first[grp] = a[len(a) // 2]
    return first


def simulate(viewe, first, P):
    """Faithful port of hedge.js simulate() (the {outcomes} path, minus per-trade
    outcomes). Returns KPIs + per-asset detail + inventory frames."""
    markETH, markBTC = first["ETH"], first["BTC"]

    def mark(a):
        return markETH if a == "ETH" else markBTC if a == "BTC" else 1.0

    start_usd = {a: pct_of(P, a) / 100.0 * P["capital"] for a in ASSETS}
    base = {a: start_usd[a] / mark(a) for a in ASSETS}
    eth = {a: start_usd[a] / mark(a) for a in ASSETS}

    inflight = []
    pending = {"ETH": False, "BTC": False, "USDC": False}
    delayB2E = max(0.0, P["delayB2E"]) * 60.0
    delayE2B = max(0.0, P["delayE2B"] or 5.0) * 60.0

    totalVol = totalN = 0
    addrVol = addrN = 0
    capVol = capN = 0
    missVol = missN = 0
    missAsset = missUsdc = 0.0
    spread = bridgeCost = bridgedUsd = 0.0
    bridgesIn = bridgesOut = 0
    per = {a: {"capVol": 0.0, "capN": 0, "missVol": 0.0, "missN": 0,
               "bridgesIn": 0, "bridgesOut": 0, "bridgedUsd": 0.0,
               "minUsd": float("inf")} for a in ASSETS}

    startTs = viewe[0][0] if viewe else 0
    lastTs = viewe[-1][0] if viewe else 0
    frameInt = max(1800.0, (lastTs - startTs) / 600.0)
    frames = []
    fb = -1

    def bridge(a, units, to, ts):
        nonlocal bridgeCost, bridgedUsd, bridgesIn, bridgesOut
        usd = units * mark(a)
        if usd < MINBRIDGE:
            return
        (eth if to == "base" else base)[a] -= units
        delay = delayE2B if to == "base" else delayB2E
        inflight.append({"a": a, "units": units, "to": to, "arrive": ts + delay})
        pending[a] = True
        bridgeCost += usd * P["bridgeBps"] / 1e4 + P["bridgeFixed"]
        bridgedUsd += usd
        if to == "base":
            bridgesIn += 1
            per[a]["bridgesIn"] += 1
        else:
            bridgesOut += 1
            per[a]["bridgesOut"] += 1
        per[a]["bridgedUsd"] += usd

    for ts, asset, side, bAmt, qAmt in viewe:
        price = qAmt / bAmt if bAmt > 0 else 0.0
        if price > 0:
            prev = markETH if asset == "ETH" else markBTC
            if prev * 0.4 <= price <= prev * 2.5:
                nv = prev * (1 - MARK_ALPHA) + price * MARK_ALPHA
                if asset == "ETH":
                    markETH = nv
                else:
                    markBTC = nv

        if inflight:
            for k in range(len(inflight) - 1, -1, -1):
                f = inflight[k]
                if f["arrive"] <= ts:
                    (base if f["to"] == "base" else eth)[f["a"]] += f["units"]
                    inflight.pop(k)
            for a in ASSETS:
                pending[a] = any(f["a"] == a for f in inflight)

        totalVol += qAmt
        totalN += 1

        fbk = int((ts - startTs) // frameInt)
        if fbk > fb:
            fb = fbk
            frames.append({
                "ts": ts,
                "ETH": base["ETH"] * markETH,
                "BTC": base["BTC"] * markBTC,
                "USDC": base["USDC"],
            })

        if P["minTrade"] <= qAmt <= P["maxTrade"]:
            addrVol += qAmt
            addrN += 1
            sp = qAmt * P["feeBps"] / 1e4
            if side == "BUY":
                ok_deliver = base[asset] >= bAmt
                ok_source = eth["USDC"] >= qAmt
                if ok_deliver and ok_source:
                    base[asset] -= bAmt
                    base["USDC"] += qAmt
                    eth[asset] += bAmt
                    eth["USDC"] -= qAmt
                    capVol += qAmt
                    capN += 1
                    spread += sp
                    per[asset]["capVol"] += qAmt
                    per[asset]["capN"] += 1
                else:
                    missVol += qAmt
                    missN += 1
                    per[asset]["missVol"] += qAmt
                    per[asset]["missN"] += 1
                    if not ok_deliver:
                        missAsset += qAmt
                    else:
                        missUsdc += qAmt
            else:  # SELL
                ok_pay = base["USDC"] >= qAmt
                ok_unwind = eth[asset] >= bAmt
                if ok_pay and ok_unwind:
                    base[asset] += bAmt
                    base["USDC"] -= qAmt
                    eth[asset] -= bAmt
                    eth["USDC"] += qAmt
                    capVol += qAmt
                    capN += 1
                    spread += sp
                    per[asset]["capVol"] += qAmt
                    per[asset]["capN"] += 1
                else:
                    missVol += qAmt
                    missN += 1
                    per[asset]["missVol"] += qAmt
                    per[asset]["missN"] += 1
                    if not ok_unwind:
                        missAsset += qAmt
                    else:
                        missUsdc += qAmt

        # min-floor rebalance: keep both chains above each asset's floor
        for a in ASSETS:
            m = mark(a)
            startU = start_usd[a] / m
            minU = startU * (P["min"][a] / 100.0)
            bv = base[a] * m
            if bv < per[a]["minUsd"]:
                per[a]["minUsd"] = bv
            if pending[a]:
                continue
            if base[a] < minU:
                bridge(a, min(startU - base[a], max(0.0, eth[a])), "base", ts)
            elif eth[a] < minU:
                bridge(a, min(startU - eth[a], max(0.0, base[a])), "ethereum", ts)

    netProfit = spread - bridgeCost
    for a in ASSETS:
        per[a]["start$"] = start_usd[a]
        per[a]["end$"] = base[a] * mark(a)
        per[a]["floor$"] = start_usd[a] * P["min"][a] / 100.0
        if per[a]["minUsd"] == float("inf"):
            per[a]["minUsd"] = start_usd[a]

    return {
        "params": P,
        "marks": {"ETH": markETH, "BTC": markBTC},
        "kpis": {
            "totalVol": totalVol, "totalN": totalN,
            "addrVol": addrVol, "addrN": addrN,
            "capVol": capVol, "capN": capN,
            "missVol": missVol, "missN": missN,
            "missAsset": missAsset, "missUsdc": missUsdc,
            "spread": spread, "bridgeCost": bridgeCost, "netProfit": netProfit,
            "bridgedUsd": bridgedUsd,
            "bridges": bridgesIn + bridgesOut,
            "bridgesIn": bridgesIn, "bridgesOut": bridgesOut,
            "capUsdPct": (capVol / addrVol * 100.0) if addrVol > 0 else 100.0,
            "capNPct": (capN / addrN * 100.0) if addrN > 0 else 100.0,
        },
        "per": per,
        "frames": frames,
        "window": {"startTs": startTs, "lastTs": lastTs},
    }


def compute(conn, P=None):
    P = P or DEFAULT_PARAMS
    viewe = load_base_trades(conn)
    first = seed_marks(viewe)
    result = simulate(viewe, first, P)
    result["nTrades"] = len(viewe)
    return result


RESULTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS sim_results (
    id          BIGSERIAL PRIMARY KEY,
    computed_at TIMESTAMPTZ DEFAULT now(),
    n_trades    INTEGER,
    result      JSONB NOT NULL
);
"""


def store(conn, result):
    with conn.cursor() as cur:
        cur.execute(RESULTS_SCHEMA)
        cur.execute(
            "INSERT INTO sim_results (n_trades, result) VALUES (%s, %s)",
            (result.get("nTrades", 0), json.dumps(result)),
        )
    conn.commit()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--print", dest="just_print", action="store_true",
                    help="compute and print the result JSON; do not write to the DB")
    args = ap.parse_args()

    conn = db.connect()
    try:
        result = compute(conn)
        if args.just_print:
            k = result["kpis"]
            print(json.dumps({"nTrades": result["nTrades"],
                              "kpis": k, "frames": len(result["frames"])}, indent=2))
        else:
            store(conn, result)
            print(f"[simulate] stored result: {result['nTrades']} trades, "
                  f"captured ${result['kpis']['capVol']:,.0f} "
                  f"({result['kpis']['capUsdPct']:.1f}%), "
                  f"net ${result['kpis']['netProfit']:,.2f}")
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
