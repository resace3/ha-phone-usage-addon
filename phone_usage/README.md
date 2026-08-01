# Phone Usage Collector

Receives Android usage-stats batches from the companion collector app, stores
them in its own SQLite database, and serves a read-only query API.

## Why its own database

Home Assistant's recorder owns `home-assistant_v2.db` — it purges on its own
schedule and migrates the schema between releases assuming it is the only
writer. This add-on writes to `/config/phone_usage.db` instead, so retention is
yours to set and an HA upgrade cannot drop the data.

Only summaries are pushed into HA as sensors. Raw events stay here.

## Configuration

| Option | Default | Meaning |
|---|---|---|
| `token` | *(empty)* | Bearer token the phone must present. **Ingest rejects everything while empty.** |
| `retention_days_raw` | `90` | How long raw events are kept. Daily totals are kept indefinitely. |
| `publish_sensors` | `true` | Push summary sensors into Home Assistant. |
| `log_level` | `info` | |

## Ports

- **8099** — ingest and query, bearer-token authenticated. This is what the
  phone talks to over the tailnet.
- **8098** — same query API plus a status page, served through HA Ingress.
  No token: Ingress is already authenticated by Home Assistant.

## API

All query routes are available on both ports (token required on 8099 only).

| Route | Purpose |
|---|---|
| `POST /v1/events` | Ingest a batch. Idempotent — re-posting inserts nothing. |
| `GET /v1/health` | Liveness. No auth. |
| `GET /v1/status` | Row counts, oldest/newest event, DB size, devices. |
| `GET /v1/summary?date=YYYY-MM-DD` | Screen time, unlocks, glances, notifications, switches. |
| `GET /v1/apps?date=YYYY-MM-DD` or `?days=N` | Per-app foreground minutes. |
| `GET /v1/apps?window=current` | Per-app minutes for the open daily bucket ("today so far"). |
| `GET /v1/timeline?date=YYYY-MM-DD` | Foreground segments for the day. |

### Which number to trust

`/v1/apps` reads the **system's own daily buckets**, which carry task-root
attribution — an in-app browser's time is credited to the host app. Those are
the authoritative totals.

`/v1/timeline` and `/v1/summary` are replayed from the **event stream**, which
is package-level only: the public `UsageEvents` API does not expose
`taskRootPackage` (only `dumpsys` does). Use the timeline for sequence and
shape, `/v1/apps` for magnitude. Getting this backwards understates
in-app-browser-heavy apps several-fold.

### Daily buckets do not start at midnight

Android's `INTERVAL_DAILY` buckets begin whenever the previous one rolled over —
often mid-morning — and the current one stays open. `?date=` therefore selects
buckets that *started* on that date, not buckets covering it. For "today so
far", use `?window=current`, which reads the single open bucket. Matching every
overlapping bucket instead would sum two ~24 h periods into one date.

## Sensors published

- `sensor.phone_screen_time_today` (minutes)
- `sensor.phone_unlocks_today` — attributes include glances without unlock
- `sensor.phone_notifications_today`
- `sensor.phone_app_switches_today`
- `sensor.phone_top_app_today` — attributes include the top-10 list
- `sensor.phone_usage_last_ingest` — attributes include stored row counts

### Sensors are republished every 5 minutes

These states are created through the Core REST API, which makes them
*ephemeral* — Home Assistant discards them on restart because no integration
owns them. A timer republishes them every 5 minutes so they reappear shortly
after any restart, rather than staying missing until the next phone sync.

## Deduplication

The events primary key is `(device_id, ts, type, pkg, cls)`, so a replayed
batch inserts nothing. The trade-off: two genuinely distinct events sharing all
five fields collapse into one. Android does emit such pairs (duplicate
`SHORTCUT_INVOCATION` entries in the same second are common) — roughly 8% of a
real backfill. That is accepted deliberately: idempotent re-sync is worth more
than preserving exact duplicates.
