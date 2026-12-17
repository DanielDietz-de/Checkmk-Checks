# Testing

## Acceptance sequence

Testing is intentionally split so failures can be isolated to the Synology collector, transport/API layer, or Checkmk layer.

### Stage A — Synology collector

**Status: completed on 2026-09-17 against the representative M365 NAS.**

Validated evidence:

- anonymous `/api/v1/status` returns `401 Unauthorized`;
- authenticated `/api/v1/ping` returns `{"ok":true}`;
- authenticated `/api/v1/status` returns valid `health`, `jobs`, and `sources` objects;
- the Microsoft 365 SQLite source reports `found: true`;
- M365 discovery returns stable `task_id` values;
- normalized `status=2` / `raw_status=6` is observed as Warning;
- `last_success_age_seconds`, runtime, latest-run age, and transferred bytes are populated;
- the upstream global health object becomes false when an unrelated enabled ABB database is missing;
- after disabling unused Active Backup for Business and restarting the DSM package, the collector reports only the M365 source and `health.ok=true` while preserving the same M365 task identity and schema.

Two sanitized live regression fixtures cover both source-side states:

- `status_live_warning_unrelated_abb_missing.json` — M365 healthy but global health false because unused ABB is still enabled;
- `status_live_m365_only_warning.json` — final M365-only configuration with `health.ok=true`.

Do not commit raw production API output. Create or update sanitized fixtures instead.

### Stage B — Special agent

Install the exact candidate on an isolated Checkmk 2.5 site. Set the Password Store reference in Setup, configure the HTTPS host, port and optional trusted CA. Verify a successful fetch and confirm that the generated command contains only a reference. A wrong hostname, untrusted certificate, redirect, expired token or malformed response must fail safely. Never put a real token on the command line.

### Stage C — Checkmk registration and discovery

Use a dedicated test host. Compare the output locally and keep secrets and tenant data out of logs.

```bash
cmk -D <nas-host>
cmk -d <nas-host>
cmk -vII <nas-host>
cmk -nv <nas-host>
```

Expected services:

```text
Synology M365 Backup Health
Synology M365 Backup <task_id>
```

### Stage D — release acceptance

Set the required IDs on Health. Compare every discovered task with DSM, including latest status, last full success, runtime and transferred bytes. Confirm metrics and graphs. Observe one full backup cycle with fresh snapshots and confirm that only a fully successful run advances last success. Simulate failures using an isolated test endpoint. Verify missing required tasks, running too long, never succeeded and recovery. Remove the test rule, disable the MKP, reload, then restore and verify discovery. Record the SHA-256, site version, times and anonymized results. A fixture replay is not a live NAS acceptance.

## Fixture scenarios

The framework includes sanitized fixtures and is intended to cover:

- healthy successful job;
- healthy M365 source with a warning/partial job;
- unrelated ABB database missing while M365 remains healthy;
- running job;
- failed job;
- no data;
- unknown status;
- M365 database/source missing;
- collector unhealthy;
- stale collection;
- empty jobs;
- malformed JSON;
- missing required top-level keys;
- HTTP 401/403/500;
- timeout/refused connection;
- renamed job with unchanged task ID;
- deleted/missing expected job.

## Repository validation

Package tests use source-contract and sanitized-fixture tests that do not require access to the production NAS. Before release, the package is also run through the repository's deterministic MKP build, security guard, package tests, and clean-site Checkmk 2.5 validation workflows.
