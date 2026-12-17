#!/usr/bin/env python3
"""Agent-based checks for Synology Active Backup for Microsoft 365.

The upstream collector exposes one global health object for every enabled
product. This plug-in intentionally derives Microsoft 365 health from the M365
source and product-scoped errors rather than blindly mirroring global
``health.ok``. Otherwise an unused/missing ABB database would make a healthy
M365 source CRIT.
"""

from __future__ import annotations

import itertools
import json
import time
import math
import re
from datetime import datetime
from collections.abc import Mapping, Sequence
from typing import Any

from cmk.agent_based.v2 import (
    AgentSection,
    CheckPlugin,
    CheckResult,
    DiscoveryResult,
    Metric,
    Result,
    Service,
    State,
    StringTable,
    check_levels,
    render,
)

Section = Mapping[str, Any]
Job = Mapping[str, Any]

_STATUS_STATE = {
    1: State.OK,
    2: State.WARN,
    3: State.OK,
    6: State.CRIT,
    8: State.WARN,
    9: State.CRIT,
    10: State.UNKNOWN,
}
_STATUS_NAME = {
    1: "OK",
    2: "Warning",
    3: "Running",
    6: "Failed",
    8: "No data",
    9: "Database missing",
    10: "Unknown",
}
_DEFAULT_LAST_SUCCESS_LEVELS = ("fixed", (30.0 * 3600.0, 48.0 * 3600.0))


def parse_synology_active_backup_m365(string_table: StringTable) -> Section:
    """Parse and minimally validate the full collector status snapshot."""

    text = "".join(itertools.chain.from_iterable(string_table))
    if not text:
        return {
            "error": "Special agent returned an empty section",
            "health": {},
            "jobs": [],
            "sources": [],
        }

    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        return {
            "error": f"Invalid JSON from special agent: {exc}",
            "health": {},
            "jobs": [],
            "sources": [],
        }

    if not isinstance(payload, dict):
        return {
            "error": "Special agent payload is not a JSON object",
            "health": {},
            "jobs": [],
            "sources": [],
        }

    health = payload.get("health")
    jobs = payload.get("jobs")
    sources = payload.get("sources")
    if not isinstance(health, dict) or not isinstance(jobs, list) or not isinstance(sources, list):
        return {
            "error": "Special agent payload has invalid health/jobs/sources types",
            "health": health if isinstance(health, dict) else {},
            "jobs": jobs if isinstance(jobs, list) else [],
            "sources": sources if isinstance(sources, list) else [],
        }

    return payload


def _m365_jobs(section: Section) -> Sequence[Job]:
    jobs = section.get("jobs", [])
    if not isinstance(jobs, list):
        return []
    return [
        job
        for job in jobs
        if isinstance(job, Mapping) and str(job.get("product", "")).lower() == "m365"
    ]


def _m365_sources(section: Section) -> Sequence[Mapping[str, Any]]:
    sources = section.get("sources", [])
    if not isinstance(sources, list):
        return []
    return [
        source
        for source in sources
        if isinstance(source, Mapping) and str(source.get("product", "")).lower() == "m365"
    ]


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _m365_collection_errors(section: Section, health: Mapping[str, Any]) -> list[str]:
    """Return only errors explicitly scoped to the upstream M365 collector."""

    errors = _string_list(health.get("collector_errors"))
    errors.extend(_string_list(section.get("errors")))
    return sorted({error for error in errors if error.lower().startswith("m365 ")})


def _task_id(job: Job) -> str:
    value = job.get("task_id")
    if type(value) not in (str, int):
        return ""
    item = str(value).strip()
    if item == "Health" or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", item):
        return ""
    return item


def _timestamp(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is not None and dt.timestamp() > 0:
            return dt.timestamp()
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _collected(section: Section) -> float | None:
    value = _number(section.get("health", {}), "collected_unix")
    if not value or value > time.time() + 60:
        return None
    if "collected_at" in section:
        stamp = _timestamp(section["collected_at"])
        if stamp is None or abs(stamp - value) > 2:
            return None
    return value


def discover_synology_active_backup_m365(section: Section) -> DiscoveryResult:
    """Always discover health plus one stable service per M365 task ID."""

    yield Service(item="Health")

    seen: set[str] = set()
    for job in _m365_jobs(section):
        task_id = _task_id(job)
        if not task_id or task_id in seen:
            continue
        seen.add(task_id)
        yield Service(item=task_id)


def _health_check(section: Section, params: Mapping[str, object]) -> CheckResult:
    error = section.get("error")
    if error:
        yield Result(state=State.UNKNOWN, summary=str(error))
        return

    health = section.get("health", {})
    if not isinstance(health, Mapping):
        yield Result(state=State.UNKNOWN, summary="Collector health object is missing")
        return

    sources = _m365_sources(section)
    if not sources:
        yield Result(state=State.CRIT, summary="No Microsoft 365 data source reported by collector")
        return

    missing_sources = [source for source in sources if source.get("found") is not True or source.get("error")]
    if missing_sources:
        errors = [str(source.get("error", "source not found")) for source in missing_sources]
        yield Result(
            state=State.CRIT,
            summary=f"{len(missing_sources)} Microsoft 365 source(s) unavailable",
            details="\n".join(errors),
        )
        return

    db_missing = _string_list(health.get("db_missing"))
    if any(product.lower() == "m365" for product in db_missing):
        yield Result(state=State.CRIT, summary="Microsoft 365 database is reported missing")
        return

    m365_errors = _m365_collection_errors(section, health)
    if m365_errors:
        yield Result(
            state=State.CRIT,
            summary=f"Microsoft 365 collector reports {len(m365_errors)} error(s)",
            details="\n".join(m365_errors),
        )
        return

    collected = _collected(section)
    if collected is None:
        yield Result(state=State.UNKNOWN, summary="Missing, inconsistent or future snapshot time")
    else:
        yield from check_levels(
            max(0.0, time.time() - collected),
            levels_upper=params.get("collector_age_upper", ("fixed", (900.0, 1800.0))),
            metric_name="synology_m365_collector_age",
            render_func=render.timespan,
            label="Collector age",
            boundaries=(0.0, None),
        )

    jobs = _m365_jobs(section)
    ids = [_task_id(job) for job in jobs]
    if "expected_tasks" in params:
        expected = [item.strip() for item in str(params["expected_tasks"]).split(",")]
        if not all(_task_id({"task_id": item}) for item in expected):
            yield Result(state=State.UNKNOWN, summary="Invalid expected task list")
            return
        missing = sorted(set(expected) - set(ids))
        if missing:
            yield Result(state=State.CRIT, summary="Missing expected tasks: " + ", ".join(missing)[:500])
            return
    if "" in ids or len(ids) != len(set(ids)):
        yield Result(state=State.UNKNOWN, summary="Invalid or duplicate M365 task ID")
        return
    if not jobs:
        yield Result(state=State.WARN, summary="Microsoft 365 source available, but no jobs found")
        return

    unrelated_missing = [product for product in db_missing if product.lower() != "m365"]
    all_errors = _string_list(health.get("collector_errors")) + _string_list(section.get("errors"))
    unrelated_errors = [
        error for error in all_errors if error.lower().startswith(("abb ", "hyperbackup "))
    ]
    details: list[str] = []
    if unrelated_missing:
        details.append(
            "Ignored missing databases for unrelated collector products: "
            + ", ".join(sorted(unrelated_missing))
        )
    if unrelated_errors:
        details.append(
            f"Ignored {len(unrelated_errors)} collector error(s) not scoped to Microsoft 365"
        )

    state = State.OK
    summary = f"Microsoft 365 source found, {len(jobs)} job(s), {len(sources)} source(s)"
    if type(health.get("ok")) is not bool:
        state = State.UNKNOWN
        summary = "Invalid collector health flag"
    elif len(unrelated_errors) < len(all_errors) or (health.get("ok") is False and not (unrelated_missing or unrelated_errors)):
        state = State.WARN
        summary = "Collector health requires investigation (unclassified error)"

    if details:
        yield Result(state=state, summary=summary, details="\n".join(details))
    else:
        yield Result(state=state, summary=summary)


def _number(job: Job, key: str) -> float | None:
    value = job.get(key)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and 0 <= value < 1e100 and math.isfinite(value):
        return float(value)
    return None


def _job_check(item: str, params: Mapping[str, object], section: Section) -> CheckResult:
    matches = [job for job in _m365_jobs(section) if _task_id(job) == item]
    if len(matches) > 1:
        yield Result(state=State.UNKNOWN, summary="Ambiguous backup task ID")
        return
    if not matches:
        yield Result(state=State.UNKNOWN, summary="Microsoft 365 backup task data is missing")
        return

    job = matches[0]
    status = job.get("status")
    if type(status) is not int:
        status = 10
    state = _STATUS_STATE.get(status, State.UNKNOWN)
    status_name = _STATUS_NAME.get(status, f"Unmapped ({status})")
    job_name = " ".join(str(job.get("job_name", "")).split())[:160] or "unnamed/redacted"
    raw_status = " ".join(str(job.get("raw_status", "")).split())[:64]
    error_code = " ".join(str(job.get("error_code", "")).split())[:64]

    summary = f"{job_name}: {status_name}"
    if raw_status:
        summary += f" (raw {raw_status})"
    if error_code not in {"", "0"}:
        summary += f", error {error_code}"

    details = [f"Task ID: {item}", f"Job name: {job_name}"]
    for key, label in (
        ("start_time", "Start"),
        ("end_time", "End"),
        ("last_success_time", "Last success"),
    ):
        value = job.get(key)
        if value:
            details.append(f"{label}: {value}")

    yield Result(state=state, summary=summary, details="\n".join(details))

    last_success_age = _number(job, "last_success_age_seconds")
    success = _timestamp(job.get("last_success_time"))
    collected = _collected(section)
    if not job.get("last_success_time"):
        yield Result(state=State.CRIT, summary="No fully successful backup run is recorded")
    elif (success is None or collected is None or last_success_age is None
          or success > collected + 2 or abs(collected - success - last_success_age) > 2):
        yield Result(state=State.UNKNOWN, summary="Invalid or inconsistent last success data")
    else:
        yield from check_levels(
            max(last_success_age, time.time() - success),
            levels_upper=params.get("last_success_age_upper", _DEFAULT_LAST_SUCCESS_LEVELS),
            metric_name="synology_m365_last_success_age",
            render_func=render.timespan,
            label="Last successful backup age",
            boundaries=(0.0, None),
        )

    backup_age = _number(job, "age_seconds")
    if backup_age is not None and status != 3:
        yield Metric("synology_m365_backup_age", backup_age)

    runtime = _number(job, "runtime_seconds")
    if status == 3:
        start = _timestamp(job.get("start_time"))
        if start is None or collected is None or start > collected + 2:
            yield Result(state=State.UNKNOWN, summary="Invalid running task start time")
        else:
            yield from check_levels(
                max(0.0, time.time() - start),
                levels_upper=params.get("runtime_upper", ("fixed", (43200.0, 86400.0))),
                metric_name="synology_m365_runtime",
                render_func=render.timespan,
                label="Running for",
                boundaries=(0.0, None),
            )
    elif runtime is not None:
        yield Metric("synology_m365_runtime", runtime)

    transferred = _number(job, "transferred_size")
    if transferred is not None:
        yield Metric("synology_m365_transferred_size", transferred)

    if type(job.get("has_data")) is not bool:
        yield Result(state=State.UNKNOWN, summary="Missing or invalid task data flag")
    elif not job["has_data"]:
        yield Result(state=State.WARN, summary="Collector marks this backup task as having no data")


def check_synology_active_backup_m365(
    item: str,
    params: Mapping[str, object],
    section: Section,
) -> CheckResult:
    """Evaluate collector health or one Microsoft 365 backup task."""

    if item == "Health":
        yield from _health_check(section, params)
        return

    error = section.get("error")
    if error:
        yield Result(state=State.UNKNOWN, summary=str(error))
        return

    yield from _job_check(item, params, section)


agent_section_synology_active_backup_m365 = AgentSection(
    name="synology_active_backup_m365",
    parse_function=parse_synology_active_backup_m365,
)

check_plugin_synology_active_backup_m365 = CheckPlugin(
    name="synology_active_backup_m365",
    service_name="Synology M365 Backup %s",
    discovery_function=discover_synology_active_backup_m365,
    check_function=check_synology_active_backup_m365,
    check_default_parameters={
        "last_success_age_upper": _DEFAULT_LAST_SUCCESS_LEVELS,
    },
    check_ruleset_name="synology_active_backup_m365",
)
