# GPU Monitor

Application-local GPU monitoring stack with an independent Python backend and Svelte frontend.

## Local checks

Run commands from the repository root through the delegating Makefile:

```bash
make test-gpu
make build-gpu
```

The root Makefile delegates into `apps/gpu-monitor` and `apps/gpu-monitor/frontend`; it does not require a shared monorepo package manager.

The [development guide](../../docs/development.md#gpu-monitor-development)
shows how to install dependencies and start a local instance.

## App-local scripts

Operational scripts live under `apps/gpu-monitor/scripts/` and resolve the application root from their own file location, so callers do not need to run them from a particular working directory.

```bash
cd apps/gpu-monitor
./scripts/run_monitoring.sh status
./scripts/run_development.sh status
```

These scripts manage tmux sessions and application ports. Do not run them as part of repository verification unless you explicitly intend to inspect or change a local runtime stack.

## GPU usage statistics

The `/usage` page (통계) and the `/api/usage/users` and `/api/usage/timeseries` endpoints report per-user GPU usage from the `gpu_usage_daily` table. The table has one row per Asia/Seoul day, server and user.

### What the numbers mean

- **GPU hours.** Each 60 s sample in `gpu_metrics` covers the time since the previous sample of the same GPU. When k users hold one GPU, each user gets 1/k of that time. The table also keeps the unshared time as `presence_minutes`.
- **Interval cap.** A gap of more than 5 minutes between samples of one GPU counts as one archive interval (`ARCHIVE_INTERVAL`, 60 s by default). A collector outage therefore never adds usage.
- **Utilization while held.** This is the average GPU utilization weighted by each user's share of the time. Values below 20% are flagged as 점유 중 유휴 (held but idle).
- **Energy.** This is GPU power draw multiplied by the user's share and the time. It excludes the rest of the server.
- **Idle.** Time on GPUs that nobody holds is stored under the reserved user `(idle)`. Linux login names cannot contain parentheses, so this name never matches a real user. Idle time is reported as lab idle GPU hours, never as a user.
- **No data.** A day without samples has no rows. The page shows such a day as 기록 없음 (no data), not as zero usage. The coverage note lists the date ranges that have rows.

### Rollup and retention

The backend runs the rollup at startup and then every 10 minutes. Each run recomputes every day that is not final, which is normally only today. A day becomes final when it was computed at least 5 minutes after it ended. The first run therefore backfills all of `gpu_metrics`. Reruns produce the same rows.

The same job deletes `gpu_metrics` rows older than `GPU_METRICS_RETENTION_DAYS` (default 400). It never deletes a day whose rollup is not final. The rollups have no retention limit. `HISTORY_DAYS` now applies only to `network_metrics`.

### Importing history from old backups

To add per-minute history from old SQLite databases, run the import once, as a user that can read the backups and write the live database:

```bash
cd apps/gpu-monitor
python -m backend.gpu_usage_import --database /var/lib/gpu-monitor/live/gpu_monitor.db OLD.db [MORE.db ...]
```

The importer detects each file's schema: the old `server_alias` and `gpu_process_metrics` schema, or the current schema. It opens sources read-only and maps servers to the live `servers` table by name. It merges samples that overlap between files and with the live archive, so each sample counts once. Then it rewrites every day that appears in a backup. Rerunning the import produces the same rows. The printed summary lists the imported date ranges and GPU hours per user, and any servers it skipped because no live server has their name.

## Production release boundary

GPU Live promotion follows the repository contract:

`local development -> optional PR or trusted direct main push -> main CI -> outbound server puller -> exact successful SHA live activation`

There is no permanent Dev server. Local tmux scripts are for inspection and development only; production Live is managed by systemd after the guarded cutover.

The Live environment must keep production database invariants in `/etc/gpu-monitor/live.env`:

```text
MONITORING_EXPECTED_SERVER_COUNT=9
MONITORING_DATABASE_BACKUP_DIR=/var/lib/gpu-monitor/live/backups
MONITORING_DATABASE_BACKUP_KEEP=5
```

With `MONITORING_EXPECTED_SERVER_COUNT` above zero, the backend guards the Live database in two places:

- **Startup.** The backend checks that the `servers` table and its `name` column exist and that the server count meets the floor, and counts the notes. It backs up the database only when `init_db` would add a table, a column or an index, and names that backup `gpu-monitor-<UTC time>-pre-schema-change.db`. Startup never deletes a backup.
- **Daily maintenance.** A background task runs `PRAGMA integrity_check`, takes an online backup named `gpu-monitor-<UTC time>.db`, and rotates the backup directory. The first run starts 24 hours after the newest daily backup, and no sooner than 10 minutes after startup. If the integrity check fails, the task skips the backup and the rotation, logs a `database_maintenance_failed` event, and posts to the Slack log channel.

Rotation keeps the newest `MONITORING_DATABASE_BACKUP_KEEP` backups of both kinds. It also keeps every pre-schema-change backup younger than 30 days. It deletes no file whose name does not match these two patterns.

Before first managed activation, validate a candidate copy made from a disposable online backup of the restored Live SQLite database. Run candidate services on non-production ports with collectors and Slack disabled, verify the nine registered server identities and readable notes, then publish the verified database to the managed Live path.

Documentation-only or Storage-only commits can pass CI without changing the GPU runtime payload. If the candidate artifact has the same GPU release digest as the active release, the puller advances `current-live-sha` and does not restart Live.

Useful server inspection commands after installation:

```bash
sudo systemctl status gpu-monitor-release-puller.timer
sudo systemctl status gpu-monitor-release-puller.service
sudo journalctl -u gpu-monitor-release-puller.service
sudo systemctl status gpu-monitor-backend@live.service
sudo systemctl status gpu-monitor-frontend@live.service
sudo systemctl status gpu-monitor-bridge@live.service
sudo -u gpu-deploy-live /usr/local/libexec/activate-release.sh status live
```

During the first managed cutover only, the legacy tmux stack remains the emergency fallback until the first promoted release and one subsequent no-op puller cycle are verified. The exact manual emergency forced-command forms are `status live` and `rollback live`; they are not the automatic deployment transport.
