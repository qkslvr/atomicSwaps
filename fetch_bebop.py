#!/usr/bin/env python3
"""
Fetch ~30 days of Bebop trade history on Base, keep ETH/USDC and BTC/USDC
target pairs, and store them in MySQL. Idempotent and resumable.

Usage:
    python fetch_bebop.py                 # full LOOKBACK_DAYS run
    python fetch_bebop.py --days 7        # custom window
    python fetch_bebop.py --append        # only fetch newer than what we have
    python fetch_bebop.py --dry-run       # fetch + parse, print, do NOT write

Pagination model
----------------
Bebop returns up to `size` entries per call, newest-first within the window,
plus `nextAvailableTimestamp` — the cursor to continue *backwards*. We loop:
request [start, end] -> store -> set end = nextAvailableTimestamp - 1 -> repeat
until the cursor is null/older than start.

Platform-wide note
------------------
/v2/trades is documented around wallet_address / source filters. If a plain
unfiltered pull returns nothing or errors, either:
  (a) set SOURCE + SOURCE_AUTH in config.py (partner flow), or
  (b) use --wallets wallets.txt to iterate a list of addresses.
The rest of the pipeline is identical in all modes.
"""

import argparse
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests

import config as C
from db import (
    connect, init_schema, upsert_trades,
    update_fetch_state, get_fetch_state,
    mark_wallet_done, get_done_wallets,
)
from normalize import normalize_trade

SCOPE = "base:platform"


def now_ns():
    return int(datetime.now(timezone.utc).timestamp() * 1_000_000_000)


def days_ago_ns(days):
    return now_ns() - days * 86_400 * 1_000_000_000


def _flatten_token_meta(metadata):
    """
    metadata.tokens may be keyed either as {addr: meta} or
    {chain_id: {addr: meta}}. Return flat {addr(lower): meta}.
    """
    out = {}
    tokens = (metadata or {}).get("tokens") or {}
    for k, v in tokens.items():
        if isinstance(v, dict) and ("symbol" in v or "decimals" in v):
            out[k.lower()] = v                      # addr -> meta
        elif isinstance(v, dict):
            for addr, meta in v.items():            # chain_id -> {addr: meta}
                out[addr.lower()] = meta
    return out


def _request(params, headers):
    last_err = None
    for attempt in range(C.MAX_RETRIES):
        try:
            r = requests.get(C.BASE_URL, params=params, headers=headers, timeout=30)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (429, 500, 502, 503, 504):
                last_err = f"HTTP {r.status_code}"
                time.sleep(C.RETRY_BACKOFF * (2 ** attempt))
                continue
            # 4xx other than 429 -> not retryable
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
        except requests.RequestException as e:
            last_err = str(e)
            time.sleep(C.RETRY_BACKOFF * (2 ** attempt))
    raise RuntimeError(f"Request failed after retries: {last_err}")


def fetch_window(start_ns, end_ns, wallet=None, dry_run=False, conn=None):
    """Page backwards through [start_ns, end_ns].

    Returns (kept, scanned, earliest_seen, latest_seen). The caller is
    responsible for persisting fetch_state (so concurrent callers can aggregate
    one write instead of contending on the single scope row)."""
    headers = {"Accept": "application/json"}
    if C.SOURCE_AUTH:
        headers["source-auth"] = C.SOURCE_AUTH

    base_params = {"start": start_ns, "size": C.PAGE_SIZE}
    if wallet:
        base_params["wallet_address"] = wallet
    if C.SOURCE:
        base_params["source"] = C.SOURCE

    cursor_end = end_ns
    kept = scanned = 0
    earliest_seen = None
    latest_seen = None

    while cursor_end > start_ns:
        params = dict(base_params, end=cursor_end)
        data = _request(params, headers)

        results = data.get("results") or []
        token_meta = _flatten_token_meta(data.get("metadata"))
        if not results:
            break

        rows = []
        for t in results:
            scanned += 1
            # All chains kept; classification is symbol-based in normalize_trade.
            row = normalize_trade(t, token_meta)
            if row is None:
                continue
            rows.append(row)
            ns = row["ts_ns"]
            earliest_seen = ns if earliest_seen is None else min(earliest_seen, ns)
            latest_seen = ns if latest_seen is None else max(latest_seen, ns)

        kept += len(rows)
        if dry_run:
            for r in rows[:5]:
                print(f"  {r['ts']} {r['pair']:9} {r['side']:4} "
                      f"{r['base_amount']:>22} {r['base_symbol']:6} @ {r['price']}")
            print(f"  ... page kept {len(rows)}/{len(results)}")
        elif rows:
            upsert_trades(conn, rows)

        nxt = data.get("nextAvailableTimestamp")
        if not nxt:
            break
        try:
            nxt_ns = int(nxt)
        except (TypeError, ValueError):
            break
        if nxt_ns >= cursor_end:   # no progress -> stop
            break
        cursor_end = nxt_ns - 1
        time.sleep(C.REQUEST_DELAY)

    return kept, scanned, earliest_seen, latest_seen


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=C.LOOKBACK_DAYS)
    ap.add_argument("--start", help="window start date YYYY-MM-DD (UTC, inclusive); "
                                    "overrides --days when set")
    ap.add_argument("--end", help="window end date YYYY-MM-DD (UTC, exclusive); "
                                  "defaults to now when only --start is given")
    ap.add_argument("--append", action="store_true",
                    help="only fetch trades newer than the latest already stored")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--wallets", help="file with one wallet address per line")
    ap.add_argument("--workers", type=int, default=1,
                    help="concurrent wallet fetchers (each gets its own DB conn)")
    ap.add_argument("--resume", action="store_true",
                    help="skip wallets already recorded done for this window")
    ap.add_argument("--skip", type=int, default=0,
                    help="skip the first N wallets in the file (coarse resume)")
    args = ap.parse_args()

    conn = None
    if not args.dry_run:
        conn = connect(create_db=True)
        init_schema(conn)

    end_ns = now_ns()
    start_ns = days_ago_ns(args.days)

    if args.start:
        d = datetime.strptime(args.start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        start_ns = int(d.timestamp() * 1_000_000_000)
        if args.end:
            e = datetime.strptime(args.end, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            end_ns = int(e.timestamp() * 1_000_000_000)

    if args.append and conn is not None:
        st = get_fetch_state(conn, SCOPE, C.CHAIN_ID)
        if st and st[1]:
            start_ns = int(st[1]) + 1   # newer than latest stored
            print(f"[append] fetching since {datetime.fromtimestamp(start_ns/1e9, timezone.utc)}")

    wallets = [None]
    if args.wallets:
        with open(args.wallets) as f:
            wallets = [w.strip() for w in f if w.strip()]

    # Run scope namespaces the processed-wallet ledger by window, so resuming a
    # different window doesn't skip the wrong wallets.
    wallet_scope = f"{args.start or ('days' + str(args.days))}:{args.end or 'now'}"

    if args.skip and args.wallets:
        wallets = wallets[args.skip:]
        print(f"[resume] skipped first {args.skip} wallets by --skip")

    if args.resume and not args.dry_run and args.wallets and conn is not None:
        done = get_done_wallets(conn, wallet_scope)
        if done:
            before = len(wallets)
            wallets = [w for w in wallets if w not in done]
            print(f"[resume] scope {wallet_scope}: {len(done)} already done, "
                  f"{before - len(wallets)} skipped, {len(wallets)} remaining")

    workers = max(1, args.workers)
    total = len(wallets)

    # Each worker thread holds its own MySQL connection (pymysql connections are
    # not safe to share across threads). Track them so we can close at the end.
    tls = threading.local()
    open_conns = []
    conns_lock = threading.Lock()

    def get_conn():
        if args.dry_run:
            return None
        c = getattr(tls, "conn", None)
        if c is None:
            c = connect(create_db=False)
            tls.conn = c
            with conns_lock:
                open_conns.append(c)
        return c

    agg_lock = threading.Lock()
    agg = {"kept": 0, "scanned": 0, "hits": 0, "done": 0, "failed": 0,
           "earliest": None, "latest": None}

    def worker(w):
        # Never let one wallet's failure (e.g. an exhausted-retry 429) kill the
        # pool. On error we log, count it, and leave the wallet UNrecorded so a
        # later --resume retries it.
        try:
            k, s, e, l = fetch_window(start_ns, end_ns, wallet=w,
                                      dry_run=args.dry_run, conn=get_conn())
            if not args.dry_run and w:
                mark_wallet_done(get_conn(), wallet_scope, w)
            failed = False
        except Exception as ex:  # noqa: BLE001 - resilience over precision here
            k = s = 0
            e = l = None
            failed = True
            err = str(ex)[:120]
        with agg_lock:
            agg["done"] += 1
            if failed:
                agg["failed"] += 1
            else:
                agg["kept"] += k
                agg["scanned"] += s
                if k:
                    agg["hits"] += 1
                if e is not None:
                    agg["earliest"] = e if agg["earliest"] is None else min(agg["earliest"], e)
                    agg["latest"] = l if agg["latest"] is None else max(agg["latest"], l)
            done = agg["done"]
            if failed and agg["failed"] <= 20:
                print(f"[warn] wallet {w} failed: {err}")
            if done % 500 == 0 or done == total:
                print(f"[fetch] {done}/{total} wallets | kept {agg['kept']} | "
                      f"scanned {agg['scanned']} | with-trades {agg['hits']} | "
                      f"failed {agg['failed']}")

    print(f"[fetch] window {datetime.fromtimestamp(start_ns/1e9, timezone.utc)} "
          f"-> {datetime.fromtimestamp(end_ns/1e9, timezone.utc)} | "
          f"{total} wallets | {workers} worker(s) | dry_run={args.dry_run}")

    if workers == 1:
        for w in wallets:
            worker(w)
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(worker, wallets))

    # One consolidated fetch_state write (uses the main connection).
    if not args.dry_run and conn is not None and agg["earliest"] is not None:
        update_fetch_state(conn, SCOPE, C.CHAIN_ID, agg["earliest"], agg["latest"])

    for c in open_conns:
        try:
            c.close()
        except Exception:
            pass

    print(f"\nDone. Kept {agg['kept']} target trades from {agg['scanned']} scanned "
          f"across {total} wallets ({agg['hits']} had target trades, "
          f"{agg['failed']} failed — rerun with --resume to retry).")
    if conn:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
