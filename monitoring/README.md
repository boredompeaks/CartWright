# Monitoring overlay -- runbook

Optional observability for a single Cartwright host. A separate compose
project (`cartwright-monitoring`) that joins the app network read-only: it
never modifies or restarts app containers, and app startup never waits on it
(app compose has no dependency on this project).

## Resource budget (4 GB host, limits not usage)

The app stack in `docker-compose.yml` carries **no** limits upstream, so the
host reserve below is its allowance; monitoring caps are sized to leave it.

| Allowance | MB (memory limit sum) |
|---|---|
| Host OS + app allowance (reserved headroom) | 2560 |
| `core`: netdata 256 + uptime-kuma 192 | 448 |
| `full` adds: prometheus 384, grafana 256, alertmanager 64, node-exporter 64, cadvisor 128, postgres-exporter 64, redis-exporter 64, blackbox-exporter 64 | 1088 |
| **Total** | **4096** |

Every service also has a CPU cap (caps, not reservations -- deliberately
summed past core count), `memswap_limit` equal to its memory limit (no swap
blowup), `pids_limit`, bounded `nofile` ulimit, and rotated json-file logs
(10m x 2). Persistence is bounded too: Prometheus TSDB retention is 7d **and**
512MB (whichever hits first), Netdata runs RAM-mode with a 32MB page cache,
Grafana logs sit on a 32MB tmpfs. Monitoring therefore cannot fill the disk
or starve the app into OOM -- it can only be OOM-killed itself, which is the
point of the caps. Host memory/disk alerts below guard the app allowance.

## Where monitoring runs

Two different questions, two different places. Set up the first one always.

| | Is the shop up? (liveness) | Is it choking? (saturation) |
|---|---|---|
| Watches | downtime, TLS expiry, 5xx on probes | shedding, breakers, lock and statement timeouts, database connections, queue age |
| Runs | **outside** this host and its provider | the `full` profile, or one central Prometheus for several shops |
| Reads | `https://<api>/health/` and `https://<storefront>/` | `:9808` on `backend` and `worker` |
| Cannot see | why it is slow | its own host dying: it dies too |

Outside checker: alert on any answer other than 200, on a timeout, and on a
certificate with under 14 days left. Poll at most once a minute. Load shedding
never refuses `/health/`, so shedding alone leaves it at 200; a 503 means the
database, the media mount or the notification pipeline is unhealthy, which
heavy load can also cause. Its `load` field is a hint for people, not something
to page on. Each web process reuses its answer for up to 10 s (15 s while a
check is stuck), so a change can take that long to show. Uptime Kuma in `core` runs on this host, so it does not replace the
outside checker.

Choose where saturation is watched:

| Host | Use |
|---|---|
| Small (1-2 GB), one shop | outside checker only, or the agent below |
| 4 GB or more, one shop | `core` and `full` here, plus the outside checker |
| Several shops | one central server, an agent on each host, plus outside checkers |

### Getting `:9808` to a central server

`:9808` has **no login and no TLS**. Never publish it on `0.0.0.0`, proxy it
through nginx or put it behind a public hostname. A bare `9808:9808` port
mapping does exactly that, and Docker's own firewall rules bypass `ufw`.

**Default: an agent on each host.** It joins the app network, scrapes locally
and pushes out over HTTPS, so no inbound port is opened. Any agent that speaks
Prometheus remote write works; with the Prometheus image already pinned here,
start it with `--enable-feature=agent`, `--config.file=/etc/prometheus/agent.yml`
and `--storage.agent.path=/tmp/agent`:

```yaml
global:
  scrape_interval: 30s
  external_labels: {store: shop-one}   # different on every host
scrape_configs:
  - job_name: backend
    static_configs: [{targets: ["backend:9808"]}]
  - job_name: worker
    static_configs: [{targets: ["worker:9808"]}]
remote_write:
  - url: https://metrics.example.com/api/v1/write
    basic_auth: {username: shop-one, password_file: /run/secrets/metrics_password}
```

The receiving side must require a login and TLS.

**If the central server has to pull:** use a private network (WireGuard,
another VPN, or VPC peering) and bind the port to that private address only.
`backend` and `worker` need different host ports. The address must exist when
Docker starts (order Docker after the VPN), or neither container starts:

```yaml
services:
  backend: {ports: ["10.8.0.2:9808:9808"]}
  worker: {ports: ["10.8.0.2:9809:9808"]}
```

Allow only the central server's address on that network, with VPN or cloud
firewall rules (`ufw` does not filter published ports). From any machine
outside it, `curl -m 5 http://<public-ip>:9808/metrics` must fail for both
ports.

**Alert rules:** an agent evaluates none, so the central server must. The rules
in `alerts.yml` assume one shop: `sum`, `max` and `absent` would mix shops and
can hide one that stopped reporting. Give each shop its own rules, with
`store="..."` in every selector.

## Quick start

```bash
cp monitoring/.env.example monitoring/.env   # fill POSTGRES_PASSWORD, GRAFANA_PASSWORD, ALERTMANAGER_WEBHOOK_URL
docker compose -f docker-compose.monitoring.yml --env-file monitoring/.env --profile core up -d
# full metrics fabric (always pair with core: Prometheus scrapes Netdata):
docker compose -f docker-compose.monitoring.yml --env-file monitoring/.env \
  --profile core --profile full up -d
```

UIs publish on `127.0.0.1` only -- reach them through an SSH tunnel, never
by opening firewall ports:

```bash
ssh -L 19999:127.0.0.1:19999 -L 3001:127.0.0.1:3001 -L 3000:127.0.0.1:3000 user@host
```

- Netdata <http://localhost:19999> | Uptime Kuma <http://localhost:3001> (create admin on first load) | Grafana <http://localhost:3000>

## The metrics fabric (all config in git)

| Layer | Source | Covered by |
|---|---|---|
| Host cpu/mem incl. NUMA `node_memory_numa_MemFree`/`MemTotal` (no `_bytes` suffix and no MemAvailable in meminfo_numa -- verified v1.8.2), disk, load, vmstat OOM kills | node-exporter (meminfo_numa collector on; single-node box just gets `node="0"`) | Prometheus job `node`, Netdata job |
| Containers cpu/mem/net/oom-events/restarts | cadvisor (`--docker_only`, no host systemd noise) | job `cadvisor`; needs Docker Engine 25.0 or newer (upgrade Docker before enabling `full`) |
| Postgres connections/locks/cache-hits/deadlocks/txn rates | postgres-exporter | job `postgres` |
| Redis memory/evictions/hit-ratio/latency | redis-exporter | job `redis` |
| App reachability | blackbox probes: `backend:8000/health/`, public storefront, TCP `db:5432`/`redis:6379` (SMTP job commented out by default -- uncomment its target in `prometheus.yml` to enable) | jobs `blackbox-http/tcp` (+`smtp` when enabled) |
| App load: requests, shedding, breakers, database errors, retries, connections, backlog | `:9808` on backend (merged over gunicorn workers) and on the Celery worker; unpublished, nothing to configure | jobs `backend`/`worker` |
| Netdata itself | its `/api/v1/allmetrics?format=prometheus` endpoint | job `netdata` (Grafana scrapes Prometheus, which scrapes Netdata) |
| Monitoring self-health | Prometheus/Grafana/Alertmanager health endpoints are scraped jobs; Uptime Kuma watches them from outside Prometheus (see checklist) | jobs `prometheus`/`alertmanager` + Kuma |

Grafana is config-as-code: datasource (uid `prometheus`, pinned) and the
"Cartwright host & containers" dashboard (host CPU/MEM/NUMA/disk/load,
container CPU/MEM/OOM/restarts, Postgres, Redis, probe status, Netdata-up)
are provisioned from `monitoring/grafana/` -- nothing that matters lives
only in Grafana's DB. Alertmanager (`full` only, 64MB) routes `severity=
critical` alerts (OOM kills, disk >=85/95%, target/probe down) to the
env-driven `ALERTMANAGER_WEBHOOK_URL`, which may be an internet address:
Alertmanager alone joins the `alert-egress` network for it. Until that URL is
set, alerts fire but reach nobody.

## Uptime Kuma monitors (click-ops checklist -- Kuma has no file config)

Create these exactly; Kuma is core profile's alert path and the watcher of
the watchers. Internal names resolve because Kuma is on the app network:

1. HTTP `http://backend:8000/health/` -- the app itself
2. HTTP `http://prometheus:9090/-/healthy` -- Prometheus (self)
3. HTTP `http://grafana:3000/api/health` -- Grafana (self)
4. HTTP `http://netdata:19999/api/v1/info` -- Netdata (self)
5. HTTP `http://alertmanager:9093/-/healthy` -- Alertmanager (full only)
6. HTTP `https://<public-storefront>/` -- outside-in view
7. TCP `db:5432`, TCP `redis:6379`, TCP `<smtp-host>:587`
8. Push monitor for Celery beat (curl its push URL from a beat task/cron) --
   a dead beat is invisible to `/health/`
9. Notifications: email/Telegram/Slack/webhook in Settings.

## Alerts (`monitoring/prometheus/alerts.yml`, validated by promtool + contract tests)

| Group | Alerts | First response |
|---|---|---|
| Availability | TargetDown, NetdataUnreachable, ProbeFailing, SlowProbe, ScrapeSlow | `docker ps`/logs for the named target; separate exporter-down from service-down before restarting anything |
| Host | HostMemoryLow (<10% avail), HostMemoryPressure (<20%), HostSwapPressure (>25% swap), HostDiskHigh (>=85%), HostDiskCritical (>=95%), HostDiskFillForecast (empty <24h at fill rate), HostLoadHigh (>2x cores), HostOOMKill | cadvisor panel / `docker stats` to find the consumer; prune images/build cache for disk -- never the postgres volume |
| App load (`cartwright-load`) | page: MoneyRequestsShed, DbConnectionsNearLimit, MoneyRetryExhausted, BacklogTooOld; warn: BreakerOpen, RequestShedRate, DbTimeoutRate, VariantAggregateDrift, LoadCollectStale, DriftCollectStale | "Server is choking" in `backend/docs/runbook-incident-recovery.md` |
| Services | PostgresDown, ConnectionsHigh, LongTransaction, Deadlocks, CacheHitLow; RedisDown, MemoryHigh, Evictions, HitRatioLow, LatencyHigh; ContainerOOM, ContainerVanished, ContainerMetricsMissing | DB/Redis: check the service container first; container OOM/vanished (crash-loop) on an app service is a deploy_guard rollback candidate. ContainerMetricsMissing: check the Docker Engine version and cadvisor logs. Note `ContainerVanished` uses cadvisor `container_last_seen` staleness |

## Rollback: deploy_guard.sh trigger chain

`scripts/deploy_guard.sh` deploys a digest- or explicit-tag-pinned candidate
(never `:latest`/bare -- refused, exit 2), requires the rollback target to
differ, pre-checks both images resolve, holds an `flock` single-deploy lock,
then: compose `--wait` health -> sustained `/health/` (3 consecutive probes
spaced 10s, bounded deadline) -> only then exit 0. Any failure re-deploys
the previously-recorded-good image (captured from the running backend if
`PREVIOUS_IMAGE` is unset; capture failure = refuse, exit 2) and exits 1 with
a loud `DEPLOY_GUARD_ROLLBACK_COMPLETE` / `_UNHEALTHY` / `_FAILED` log line.
`--dry-run` validates and prints the plan without touching anything.

```bash
CARTWRIGHT_IMAGE=ghcr.io/...:v1.0.1@sha256:<digest> \
PREVIOUS_IMAGE=ghcr.io/...:v1.0.0@sha256:<digest> \
  scripts/deploy_guard.sh            # add --dry-run to rehearse
```

The guard layers `docker-compose.guard.yml` last (app compose itself is
untouched) so the candidate image truly reaches backend/worker/beat. On
UAT, layer the same files release-uat.sh uses and never start the bundled
db/redis: `COMPOSE_FILES=docker-compose.yml:compose.uat.yml
COMPOSE_NO_DEPS=1 scripts/deploy_guard.sh`. Likewise on UAT set
`CARTWRIGHT_APP_NETWORK=cartwright-net`, replace the `backend` probe hostname
with the UAT backend's container/service name if needed, and set the
blackbox `Host` header to the first `DJANGO_ALLOWED_HOSTS` entry.

Never roll back with `deploy_guard.sh` after `release.sh` has migrated the
DB -- the guard restores the image only, not the schema; use expand/contract
migrations so the old code tolerates the new schema.

**Manual rollback (guard bypassed/unavailable):** set the deployment image
back to the recorded-good digest from the last green deploy (the digest in
the guard log / registry), then `docker compose up -d --wait backend worker
beat` and confirm `/health/` answers three times spaced 10s apart. Do not
roll forward onto a mutable tag to "fix" it.

## Security notes

- `:9808` has no login: see "Getting `:9808` to a central server" before
  scraping it from another machine.
- Only loopback ports are published; use SSH tunnels. Prometheus and
  Alertmanager publish nothing at all.
- Monitoring network is `internal: true` (no egress). Documented egress
  exceptions via the app segment: Prometheus (scrapes the app's `:9808`), Netdata (notifications/cloud if enabled --
  disabled in shipped conf), Kuma (notification providers, public monitors),
  blackbox (public storefront/SMTP probes), exporters (app reachability).
  Alertmanager reaches its webhook through `alert-egress`. Grafana joins
  `grafana-access` so its loopback port works; that network has no internet
  egress.
- Straitjacket per service: read-only rootfs + tmpfs where writable,
  `cap_drop: ALL` (only Netdata `SYS_PTRACE` for process accounting,
  cadvisor `SYS_ADMIN` for cgroupfs walks, and Kuma `CHOWN`/`SETUID`/
  `SETGID` for its entrypoint drop), `no-new-privileges`, non-root user
  where the image supports it (Grafana/Prometheus/Alertmanager/exporters
  and Netdata as `201:201` -- root under `cap_drop: ALL` cannot write a
  fresh netdata-owned volume and crash-loops; Kuma/cadvisor entrypoints
  need their documented exceptions -- cadvisor was previously
  `privileged: true`, now is not).
- No Docker socket is mounted into Netdata: as `201:201` it cannot read
  the host's `root:docker` 0660 socket, so a mount would be inert.
  Cadvisor covers container metrics; Netdata is host-only here.
- All secrets are env-only (`monitoring/.env`): Grafana admin password is
  `:?`-required, the Alertmanager webhook URL comes from the env via a
  startup-rendered config template (v0.27 does not expand env vars itself).

## Upgrades, restore, and clock sanity

- Image pins are explicit version tags in the compose file (e.g. Netdata
  `v2.13.0`, Kuma `1.23.17` -- never `stable`/`latest`/major-only); upgrade = bump the tag,
  `docker compose ... pull`, `up -d`, watch healthchecks. Nothing to migrate.
- State lives in named volumes (`prometheus_data`, `grafana_data`,
  `kuma_data`, `netdata_*`, `alertmanager_data`); dashboards/alerts/provisioning
  are in git, so a lost Grafana volume rebuilds identically. Back up volumes
  with the same host backup as `postgres_data` if you need history.
- Keep host NTP sync healthy (`timedatectl`): every timestamp, retention
  window, and `predict_linear` forecast above assumes sane host time.

## Intentionally not included

No HA/clustering, no second host, no external TSDB -- this is a single-box
4GB overlay; if the host dies, monitoring dies with it (Kuma on-box cannot
page about a dead box; point one Kuma monitor at a copy of its status URL
from off-box if that matters). No Razorpay exporter exists; watch webhook failures in Sentry.
