# atomicSwaps — deploy guide

Two halves: **your server** (Postgres + cron ingest + precompute + token API) and
**Vercel** (static Main-sim frontend + a serverless proxy that injects the token).
The browser never touches Postgres and never sees the token.

```
YOUR SERVER                                    VERCEL            BROWSER
Postgres (localhost:5432, NOT exposed)
  ▲ writes          ▲ reads
  │                 │
cron: fetch_bebop   api_server.py  ── HTTPS ──►  /api/result  ◄──►  index.html
      simulate.py   (:8000, token)   (Caddy :443)  (proxy, token)
```

## 1. Your server

### Postgres (stays on localhost)
Keep `listen_addresses = 'localhost'` in `postgresql.conf` — do **not** expose 5432.
Create a database and two roles:

```sql
CREATE DATABASE atomicswaps;
-- read/write for the cron ingester
CREATE ROLE ingest LOGIN PASSWORD '...';
GRANT ALL ON DATABASE atomicswaps TO ingest;
-- read-only for the API (least privilege)
CREATE ROLE api_ro LOGIN PASSWORD '...';
```
After the first `simulate.py` run creates the tables, grant the read role:
```sql
GRANT CONNECT ON DATABASE atomicswaps TO api_ro;
GRANT USAGE ON SCHEMA public TO api_ro;
GRANT SELECT ON sim_results TO api_ro;
```

### Python env
```bash
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt -r requirements-server.txt
```

### Env vars (put in a root-owned `.env`, never commit)
```
DATABASE_URL=postgresql://ingest:...@127.0.0.1:5432/atomicswaps
DUNE_KEY=...            # only for rebuilding wallets.txt
API_TOKEN=<long-random-secret>
```
Generate the token: `openssl rand -hex 32`.

### Daily cron (ingest → precompute)
`fetch_wallets_dune.py` is heavy (Dune); run it **weekly**. Ingest + simulate run daily:
```cron
# minute hour … — adjust to taste
30 4  * * 1  cd /srv/atomicSwaps && set -a && . .env && set +a && ./venv/bin/python fetch_wallets_dune.py
0  5  * * *  cd /srv/atomicSwaps && set -a && . .env && set +a && ./venv/bin/python fetch_bebop.py --wallets wallets.txt --append --workers 4 && ./venv/bin/python simulate.py
```
`simulate.py` reads with the ingest role (needs the trades). The API reads `sim_results` with `api_ro`.

### Token API (behind TLS)
Run under gunicorn, bound to localhost; Caddy terminates TLS and proxies:
```ini
# /etc/systemd/system/atomicswaps-api.service
[Service]
WorkingDirectory=/srv/atomicSwaps
EnvironmentFile=/srv/atomicSwaps/.env
ExecStart=/srv/atomicSwaps/venv/bin/gunicorn -w 2 -b 127.0.0.1:8000 api_server:app
Restart=always
[Install]
WantedBy=multi-user.target
```
```
# Caddyfile — automatic HTTPS
data.yourdomain.com {
    reverse_proxy 127.0.0.1:8000
}
```
`systemctl enable --now atomicswaps-api` + `systemctl reload caddy`.
Verify: `curl -H "Authorization: Bearer $API_TOKEN" https://data.yourdomain.com/result`.

> Note: the API can use the `api_ro` role instead of `ingest` — point a second
> `DATABASE_URL` at `api_ro` in the systemd EnvironmentFile for least privilege.

## 2. Vercel

Push this repo to GitHub (`atomicSwaps`) and import it in Vercel. `vercel.json`
serves `web/` statically and auto-detects `api/result.js`. Set two env vars
(Project → Settings → Environment Variables):

```
RESULTS_API_URL    = https://data.yourdomain.com
RESULTS_API_TOKEN  = <same value as API_TOKEN on the server>
```

Deploy. The site calls same-origin `/api/result`; the serverless proxy adds the
bearer token and forwards to your server. Nothing sensitive reaches the browser.

## Security checklist
- [ ] Postgres bound to localhost only; 5432 not in any firewall allow rule.
- [ ] `api_ro` role has `SELECT` on `sim_results` only.
- [ ] `API_TOKEN` is 32+ random bytes; rotate by updating `.env` + Vercel and restarting.
- [ ] Only 443 open publicly (Caddy). API process listens on 127.0.0.1.
- [ ] `.env` is root-owned `chmod 600`, git-ignored.
