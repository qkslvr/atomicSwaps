#!/usr/bin/env python3
"""
Fetch the distinct Bebop takers from Dune and write them to wallets.txt.

Runs this query on Dune Analytics:

    SELECT DISTINCT taker AS traders FROM bebop.trades

then collects the `traders` column into a deduped, one-address-per-line file
that fetch_bebop.py can consume via `--wallets wallets.txt`.

Usage:
    python fetch_wallets_dune.py                  # -> wallets.txt
    python fetch_wallets_dune.py -o takers.txt    # custom output path

Auth:
    Set DUNE_KEY in config.py (from https://dune.com/settings/api).
    Optionally set DUNE_QUERY_ID to reuse an existing saved query instead of
    creating a fresh one on every run.
"""

import argparse
import sys
import time

import requests

import config as C

DUNE_API = "https://api.dune.com/api/v1"
QUERY_SQL = "SELECT DISTINCT taker AS traders FROM bebop.trades"

# How long to wait for an execution to finish, and how often to poll.
POLL_INTERVAL = 3.0      # seconds
POLL_TIMEOUT = 1800      # seconds (30 min)
RESULTS_PAGE = 1000      # rows per results page
PAGE_DELAY = 0.3         # polite delay between result pages (seconds)
MAX_RETRIES = 6          # retries on 429 / transient 5xx
RETRY_BACKOFF = 2.0      # base seconds, exponential


def _headers():
    if not C.DUNE_KEY:
        sys.exit("error: DUNE_KEY is not set in config.py")
    return {"X-Dune-Api-Key": C.DUNE_KEY}


def _request(method, url, **kwargs):
    """HTTP with retry/backoff on 429 and transient 5xx. Honors Retry-After."""
    kwargs.setdefault("headers", _headers())
    kwargs.setdefault("timeout", 60)
    for attempt in range(MAX_RETRIES):
        r = requests.request(method, url, **kwargs)
        if r.status_code in (429, 500, 502, 503, 504):
            wait = RETRY_BACKOFF * (2 ** attempt)
            ra = r.headers.get("Retry-After")
            if ra:
                try:
                    wait = max(wait, float(ra))
                except ValueError:
                    pass
            print(f"  ...HTTP {r.status_code}, retrying in {wait:.0f}s")
            time.sleep(wait)
            continue
        return r
    sys.exit(f"error: gave up after {MAX_RETRIES} retries on {url}")


def _create_query():
    """Create a private Dune query for QUERY_SQL and return its id."""
    r = _request(
        "POST",
        f"{DUNE_API}/query",
        json={
            "name": "bebop distinct takers (auto)",
            "query_sql": QUERY_SQL,
            "is_private": True,
        },
    )
    if r.status_code != 200:
        sys.exit(
            f"error: could not create Dune query (HTTP {r.status_code}): "
            f"{r.text[:300]}\n"
            "If your plan lacks query-CRUD, create the query in the Dune UI "
            "and set DUNE_QUERY_ID in config.py."
        )
    return r.json()["query_id"]


def _execute(query_id):
    """Kick off an execution and return its execution_id."""
    r = _request("POST", f"{DUNE_API}/query/{query_id}/execute")
    if r.status_code != 200:
        sys.exit(f"error: execute failed (HTTP {r.status_code}): {r.text[:300]}")
    return r.json()["execution_id"]


def _wait(execution_id):
    """Poll execution status until it completes; exit on failure/timeout."""
    deadline = time.time() + POLL_TIMEOUT
    while time.time() < deadline:
        r = _request("GET", f"{DUNE_API}/execution/{execution_id}/status")
        r.raise_for_status()
        state = r.json().get("state")
        if state == "QUERY_STATE_COMPLETED":
            return
        if state in ("QUERY_STATE_FAILED", "QUERY_STATE_CANCELLED",
                     "QUERY_STATE_EXPIRED"):
            sys.exit(f"error: execution ended in state {state}")
        print(f"  ...{state}")
        time.sleep(POLL_INTERVAL)
    sys.exit("error: timed out waiting for Dune execution")


def _iter_rows(execution_id):
    """Yield result rows, following pagination via next_offset."""
    offset = 0
    while True:
        r = _request(
            "GET",
            f"{DUNE_API}/execution/{execution_id}/results",
            params={"limit": RESULTS_PAGE, "offset": offset},
            timeout=120,
        )
        r.raise_for_status()
        body = r.json()
        rows = (body.get("result") or {}).get("rows") or []
        for row in rows:
            yield row
        nxt = body.get("next_offset")
        if nxt is None or not rows:
            break
        offset = nxt
        time.sleep(PAGE_DELAY)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("-o", "--output", default="wallets.txt",
                    help="output file (default: wallets.txt)")
    args = ap.parse_args()

    query_id = C.DUNE_QUERY_ID
    if query_id:
        print(f"[dune] using saved query {query_id}")
    else:
        print("[dune] creating query for distinct takers...")
        query_id = _create_query()
        print(f"[dune] created query {query_id}")

    print("[dune] executing...")
    execution_id = _execute(query_id)
    _wait(execution_id)

    print("[dune] fetching results...")
    seen = set()
    ordered = []
    for row in _iter_rows(execution_id):
        addr = row.get("traders")
        if not addr:
            continue
        addr = str(addr).strip().lower()
        if addr and addr not in seen:
            seen.add(addr)
            ordered.append(addr)

    with open(args.output, "w") as f:
        f.write("\n".join(ordered) + ("\n" if ordered else ""))

    print(f"[dune] wrote {len(ordered)} wallets -> {args.output}")
    if not ordered:
        print("[dune] (no rows returned — check the query/table name on Dune)")


if __name__ == "__main__":
    sys.exit(main())
