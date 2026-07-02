"""
Neon Postgres persistence for Bebop trades (ported from the local-MySQL version).

Idempotent and resumable: tx_hash is the primary key, so re-running over an
overlapping window does INSERT ... ON CONFLICT (tx_hash) DO UPDATE and never
duplicates a trade. A separate fetch_state table tracks how far back each
(scope, chain_id) cursor has reached so you can resume / append later.

One row per trade. Every target trade is a 1:1 cross between an {ETH|BTC} asset
and USDC, flattened into explicit base/quote columns:

    side         : 'BUY'  = taker bought the base asset (sold USDC)
                   'SELL' = taker sold the base asset (received USDC)
    base_group   : 'ETH' | 'BTC'
    base_amount  : human units (decimals applied)
    quote_amount : USDC human units
    price        : quote_amount / base_amount  (USDC per base unit)
"""

import psycopg2
from psycopg2.extras import execute_batch

from config import DATABASE_URL


SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS trades (
        tx_hash          TEXT          PRIMARY KEY,
        chain_id         INTEGER       NOT NULL,
        chain            TEXT,                              -- network name, e.g. 'base'
        ts               TIMESTAMP     NOT NULL,            -- UTC, millisecond precision
        ts_ns            BIGINT        NOT NULL,
        route            TEXT,
        status           TEXT,
        gasless          SMALLINT,
        taker            TEXT,
        receiver         TEXT,

        side             TEXT          NOT NULL CHECK (side IN ('BUY','SELL')),
        pair             TEXT          NOT NULL,            -- 'ETH/USDC' | 'BTC/USDC'

        base_group       TEXT          NOT NULL,            -- 'ETH' | 'BTC'
        base_token       TEXT          NOT NULL,            -- contract address
        base_symbol      TEXT,
        base_amount      NUMERIC(38,18) NOT NULL,
        base_amount_usd  NUMERIC(38,8),

        quote_token      TEXT          NOT NULL,            -- USDC address
        quote_symbol     TEXT,
        quote_amount     NUMERIC(38,18) NOT NULL,
        quote_amount_usd NUMERIC(38,8),

        price            NUMERIC(38,18),                    -- USDC per 1 base unit
        volume_usd       NUMERIC(38,8),
        gas_fee_usd      NUMERIC(38,8),
        partner_fee_bps  TEXT,

        inserted_at      TIMESTAMPTZ   DEFAULT now()
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_trades_ts       ON trades (ts);",
    "CREATE INDEX IF NOT EXISTS idx_trades_pair_ts  ON trades (pair, ts);",
    "CREATE INDEX IF NOT EXISTS idx_trades_side_ts  ON trades (side, ts);",
    "CREATE INDEX IF NOT EXISTS idx_trades_chain_ts ON trades (chain, ts);",
    """
    CREATE TABLE IF NOT EXISTS processed_wallets (
        scope        TEXT NOT NULL,   -- run namespace, e.g. window dates
        wallet       TEXT NOT NULL,
        processed_at TIMESTAMPTZ DEFAULT now(),
        PRIMARY KEY (scope, wallet)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS fetch_state (
        scope        TEXT NOT NULL,   -- e.g. 'base:platform'
        chain_id     INTEGER NOT NULL,
        earliest_ns  BIGINT,          -- oldest ts reached so far
        latest_ns    BIGINT,          -- newest ts seen so far
        updated_at   TIMESTAMPTZ DEFAULT now(),
        PRIMARY KEY (scope, chain_id)
    );
    """,
]


def connect(create_db=False):
    """Return a Neon connection. `create_db` is accepted for call-site
    compatibility with the old MySQL layer but is a no-op — the Neon database
    is provisioned in the Neon console, not created on connect."""
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not set (export it in the environment)")
    return psycopg2.connect(DATABASE_URL)


def init_schema(conn):
    with conn.cursor() as cur:
        for stmt in SCHEMA:
            cur.execute(stmt)
    conn.commit()


UPSERT = """
INSERT INTO trades (
    tx_hash, chain_id, chain, ts, ts_ns, route, status, gasless, taker, receiver,
    side, pair, base_group, base_token, base_symbol, base_amount, base_amount_usd,
    quote_token, quote_symbol, quote_amount, quote_amount_usd,
    price, volume_usd, gas_fee_usd, partner_fee_bps
) VALUES (
    %(tx_hash)s, %(chain_id)s, %(chain)s, %(ts)s, %(ts_ns)s, %(route)s, %(status)s, %(gasless)s,
    %(taker)s, %(receiver)s, %(side)s, %(pair)s, %(base_group)s, %(base_token)s,
    %(base_symbol)s, %(base_amount)s, %(base_amount_usd)s, %(quote_token)s,
    %(quote_symbol)s, %(quote_amount)s, %(quote_amount_usd)s, %(price)s,
    %(volume_usd)s, %(gas_fee_usd)s, %(partner_fee_bps)s
)
ON CONFLICT (tx_hash) DO UPDATE SET
    status     = EXCLUDED.status,
    volume_usd = EXCLUDED.volume_usd,
    gas_fee_usd = EXCLUDED.gas_fee_usd,
    price      = EXCLUDED.price;
"""


def upsert_trades(conn, rows):
    """rows: list of dicts matching UPSERT keys. Returns count submitted."""
    if not rows:
        return 0
    with conn.cursor() as cur:
        execute_batch(cur, UPSERT, rows, page_size=200)
    conn.commit()
    return len(rows)


def update_fetch_state(conn, scope, chain_id, earliest_ns, latest_ns):
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO fetch_state (scope, chain_id, earliest_ns, latest_ns)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (scope, chain_id) DO UPDATE SET
                earliest_ns = LEAST(COALESCE(fetch_state.earliest_ns, EXCLUDED.earliest_ns),
                                    EXCLUDED.earliest_ns),
                latest_ns   = GREATEST(COALESCE(fetch_state.latest_ns, EXCLUDED.latest_ns),
                                    EXCLUDED.latest_ns),
                updated_at  = now();
            """,
            (scope, chain_id, earliest_ns, latest_ns),
        )
    conn.commit()


def mark_wallet_done(conn, scope, wallet):
    """Record a wallet as fully processed for this run scope (idempotent)."""
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO processed_wallets (scope, wallet) VALUES (%s, %s) "
            "ON CONFLICT (scope, wallet) DO NOTHING",
            (scope, wallet),
        )
    conn.commit()


def get_done_wallets(conn, scope):
    """Set of wallets already processed for this run scope."""
    with conn.cursor() as cur:
        cur.execute("SELECT wallet FROM processed_wallets WHERE scope=%s", (scope,))
        return {r[0] for r in cur.fetchall()}


def get_fetch_state(conn, scope, chain_id):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT earliest_ns, latest_ns FROM fetch_state "
            "WHERE scope=%s AND chain_id=%s",
            (scope, chain_id),
        )
        return cur.fetchone()  # (earliest_ns, latest_ns) or None
