## Demo-Day Runbook (Experiment)

### 1) Pre-flight (5 min)

Run:

```bash
cd ~/zulip
tools/experiment-runtime status
```

If any old `run-dev` exists, stop it:

```bash
tools/experiment-runtime stop-dev
```

### 2) Start demo mode

Use the streamlined mode (lower overhead than normal dev):

```bash
cd ~/zulip
source .venv/bin/activate
tools/experiment-runtime start-demo
```

### 3) Live health checks during session

In a second terminal, watch DB usage:

```bash
watch -n 2 "sudo -u postgres psql -Atqc \"SELECT usename||':'||state||':'||count(*) FROM pg_stat_activity GROUP BY usename,state ORDER BY count(*) DESC;\""
```

If the site becomes slow/unresponsive:

```bash
sudo systemctl restart postgresql
tools/experiment-runtime stop-dev
tools/experiment-runtime start-demo
```

### 4) End session

```bash
tools/experiment-runtime stop-dev
```

### Notes

- This host currently routes public traffic through `run-dev` (`/etc/nginx/sites-available/mtmexp.duckdns.org` proxies to `127.0.0.1:9991`).
- Polling has been reduced to active-team only with slower interval and backoff in `templates/zerver/experiment_dashboard.html`.
- PostgreSQL `max_connections` was increased from `100` to `200`.

