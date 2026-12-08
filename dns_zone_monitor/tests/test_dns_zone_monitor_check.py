"""Exercise Checkmk service and inventory contracts using minimal public-API stand-ins."""
import importlib.util
import json
from pathlib import Path
import sys
import time
from types import ModuleType, SimpleNamespace
from enum import IntEnum

import pytest


class FakeState(IntEnum):
    OK = 0
    WARN = 1
    CRIT = 2
    UNKNOWN = 3


@pytest.fixture
def check(monkeypatch):
    api = ModuleType("cmk.agent_based.v2")
    for name in ("AgentSection", "CheckPlugin", "InventoryPlugin", "Metric", "Result", "Service", "TableRow"):
        setattr(api, name, lambda *args, **kwargs: SimpleNamespace(args=args, **kwargs))
    api.State = FakeState
    monkeypatch.setitem(sys.modules, "cmk.agent_based.v2", api)
    path = Path(__file__).parents[1] / "src/dns_zone_monitor/agent_based/dns_zone_monitor.py"
    spec = importlib.util.spec_from_file_location("dns_zone_monitor_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_discovery_even_on_failed_collection(check):
    section = check.parse_dns_zone_monitor([[json.dumps({"zone": "example.test.", "ok": False, "error": "failed"})]])
    items = [service.item for service in check.discover_dns_zone_monitor(section)]
    assert len(items) == 5
    assert next(check.check_dns_zone_monitor("example.test. Collection", section)).state == FakeState.CRIT
    assert next(check.check_dns_zone_monitor("example.test. Changes", section)).state == FakeState.UNKNOWN


def test_duplicate_payload_rejected(check):
    row = [json.dumps({"zone": "example.test.", "ok": False})]
    with pytest.raises(ValueError):
        check.parse_dns_zone_monitor([row, row])


def test_stale_data_never_ok_or_inventoried(check):
    data = {"example.test.": {"ok": True, "observed_at": time.time() - 301, "records": []}}
    assert next(check.check_dns_zone_monitor("example.test. Integrity", data)).state == FakeState.UNKNOWN
    assert list(check.inventory_dns_zone_monitor(data)) == []


def test_full_inventory_and_protected_change(check):
    data = {"example.test.": {"ok": True, "observed_at": time.time(), "records": [
        ["www.example.test.", "A", 300, "c0000201", "192.0.2.1"]
    ], "changes": {"state": 2, "summary": "protected change", "count": 1, "details": ["old -> new"]}}}
    assert next(check.check_dns_zone_monitor("example.test. Changes", data)).state == FakeState.CRIT
    entry = next(check.inventory_dns_zone_monitor(data))
    assert entry.key_columns["owner"] == "www.example.test."
    assert entry.inventory_columns["ttl"] == 300
