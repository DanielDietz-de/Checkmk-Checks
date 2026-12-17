# Architecture

## Goal

Monitor Synology Active Backup for Microsoft 365 in Checkmk without reimplementing Synology's internal database discovery and normalization logic.

## Data flow

```text
Microsoft 365
    |
    v
Synology Active Backup for Microsoft 365
    |
    v
Synology SQLite data
    |
    v
pthoelken/synology-activebackup-zabbixmonitor
    |  read-only collector
    |  GET /api/v1/status
    v
Checkmk special agent
    |
    v
<<<synology_active_backup_m365:sep(0)>>>
    |
    +--> global health service
    +--> one service per stable task_id
```

## Responsibility boundary

### Upstream DSM collector

The external collector owns:

- locating and reading the Synology Active Backup databases;
- understanding the current Synology database schema;
- mapping raw M365 records into normalized jobs;
- collector/cache health;
- the DSM package lifecycle;
- the authenticated API.

### Checkmk integration

This repository owns:

- retrieving one complete status snapshot per Checkmk execution;
- authenticating without exposing the API token in the process list on Checkmk 2.5;
- validating the API response before emitting a Checkmk section;
- discovering the health service and M365 task services;
- evaluating Checkmk states;
- age/runtime/size metrics and threshold rules;
- stale-data, missing-database, and missing-job policy;
- Checkmk MKP packaging and compatibility tests.

## API contract

The special agent consumes:

```text
GET /api/v1/status
Authorization: Bearer <token>
```

The response must be a JSON object with:

```text
health
jobs
sources
```

Only a single status request is performed per polling cycle. This avoids inconsistent service states caused by collecting health and individual jobs at different points in time.

## Service identity

The Synology `task_id` is the persistent Checkmk item.

The `job_name` is explicitly **not** used as the service identity because administrators can rename a task without creating a new underlying backup task. This keeps history and service configuration bound to the technical job rather than its display label.

## Initial state model

Normalized upstream statuses are currently interpreted conservatively:

| Upstream status | Meaning | Initial Checkmk state |
| ---: | --- | --- |
| `1` | OK | OK |
| `2` | Warning / partial / skipped | WARN |
| `3` | Running | OK |
| `6` | Failed | CRIT |
| `8` | No data | WARN |
| `9` | Database missing | CRIT |
| `10` | Unknown | UNKNOWN |

The real NAS acceptance payload is authoritative for finalizing edge cases.

## Health service

`Synology M365 Backup Health` exists independently of per-job discovery. It is intended to detect conditions that would otherwise cause services to disappear silently:

- collector not healthy;
- collector data stale;
- M365 data source/database absent;
- collector errors;
- no M365 jobs where jobs are expected.

Set the expected_tasks parameter on Health. An absent configured task yields CRIT independently of discovery. A missing discovered item yields UNKNOWN. Duplicate IDs yield UNKNOWN because selecting the first source could hide a failure. The collector reads historical logs, so a deleted task may remain visible until its history expires. Last-success age continues to advance in that case.

## Network and trust boundaries

Use verified HTTPS with an optional private CA or an explicitly configured encrypted tunnel. The collector itself defaults to HTTP.

See [`SECURITY.md`](SECURITY.md).
