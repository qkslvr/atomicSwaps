#!/usr/bin/env python3
"""
Thin read-only HTTPS API for the atomicSwaps Main-sim dashboard.

Runs on the SAME server as Postgres (which stays bound to localhost and is never
exposed). It has one token-guarded endpoint returning the latest precomputed
`sim_results` row. Vercel's serverless proxy calls this with a bearer token; the
browser never sees the token or touches the database.

Env:
    DATABASE_URL   localhost Postgres DSN (same one the cron uses)
    API_TOKEN      shared secret; callers must send `Authorization: Bearer <token>`

Run behind a TLS reverse proxy (Caddy/nginx) so only :443 is public:
    DATABASE_URL=... API_TOKEN=... \
        gunicorn -w 2 -b 127.0.0.1:8000 api_server:app

See DEPLOY.md for the Caddy + systemd setup.
"""

import hmac
import os

from flask import Flask, abort, jsonify, request

import db  # reuse the ingestion connection layer

API_TOKEN = os.environ.get("API_TOKEN", "")

app = Flask(__name__)


def _authorized():
    """Constant-time bearer-token check. Fails closed if API_TOKEN is unset."""
    if not API_TOKEN:
        return False
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return False
    return hmac.compare_digest(auth[7:], API_TOKEN)


@app.get("/health")
def health():
    return jsonify({"ok": True})


@app.get("/result")
def result():
    if not _authorized():
        abort(401)
    conn = db.connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT computed_at, n_trades, result "
                "FROM sim_results ORDER BY id DESC LIMIT 1"
            )
            row = cur.fetchone()
    finally:
        conn.close()
    if not row:
        return jsonify({"error": "no results yet — run simulate.py"}), 404
    computed_at, n_trades, res = row
    # psycopg2 decodes JSONB to a Python object already.
    return jsonify({
        "computed_at": computed_at.isoformat(),
        "n_trades": n_trades,
        "result": res,
    })


if __name__ == "__main__":
    # Dev only — in production run under gunicorn behind TLS.
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "8000")))
