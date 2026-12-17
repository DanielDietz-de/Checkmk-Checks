"""Exercise the plug-in, executable and command builder without a Checkmk dependency."""

import copy
import importlib.machinery
import importlib.util
import json
import sys
from contextlib import nullcontext
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
NAME = "synology_active_backup_m365"
BASE = ROOT / "src" / NAME
NOW = 1789596000


def load(path):
    loader = importlib.machinery.SourceFileLoader(path.stem, str(path))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


def levels(value, *, levels_upper, **kwargs):
    if levels_upper[0] == "fixed":
        warn, crit = levels_upper[1]
        yield SimpleNamespace(state="CRIT" if value >= crit else "WARN" if value >= warn else "OK")


@pytest.fixture()
def plugins(monkeypatch):
    stub = SimpleNamespace(AgentSection=SimpleNamespace, CheckPlugin=SimpleNamespace,
        CheckResult=list, DiscoveryResult=list, Metric=lambda *args: args, Result=SimpleNamespace,
        Service=SimpleNamespace, State=SimpleNamespace(OK="OK", WARN="WARN", CRIT="CRIT", UNKNOWN="UNKNOWN"),
        StringTable=list, render=SimpleNamespace(timespan=str), check_levels=levels, parser_add_secret_option=Mock(),
        resolve_secret_option=Mock(), HostConfig=object, SpecialAgentCommand=SimpleNamespace,
        SpecialAgentConfig=SimpleNamespace, noop_parser=Mock())
    for name in ("cmk.agent_based.v2", "cmk.password_store.v1_unstable", "cmk.server_side_calls.v1"):
        monkeypatch.setitem(sys.modules, name, stub)
    check = load(BASE / "agent_based" / (NAME + ".py"))
    check.time = SimpleNamespace(time=lambda: NOW)
    return (check, load(BASE / "libexec" / ("agent_" + NAME)), load(BASE / "server_side_calls/special_agent.py"))


def fixture(name):
    return json.loads((ROOT / "tests/fixtures" / ("status_" + name + ".json")).read_text())


@pytest.fixture()
def data():
    return fixture("success")


def states(plugins, data, item="17", **params):
    return {r.state for r in plugins[0].check_synology_active_backup_m365(item, params, data)
            if hasattr(r, "state")}


def stamp(age):
    return datetime.fromtimestamp(NOW - age, timezone.utc).isoformat()


@pytest.mark.parametrize("code,state", [(1,"OK"), (2,"WARN"), (3,"OK"), (6,"CRIT"), (8,"WARN"),
                                        (9,"CRIT"), (10,"UNKNOWN"), (99,"UNKNOWN"), (True,"UNKNOWN")])
def test_status(plugins, data, code, state):
    data["jobs"][0]["status"] = code
    assert states(plugins, data) == {state, "OK"}


@pytest.mark.parametrize("hours,state", [(0,"OK"), (29,"OK"), (30,"WARN"), (48,"CRIT")])
def test_success_age(plugins, data, hours, state):
    age = hours * 3600
    data["jobs"][0].update(last_success_age_seconds=age, last_success_time=stamp(age))
    assert states(plugins, data) == {state, "OK"}


def test_never_succeeded(plugins, data):
    job = data["jobs"][0]
    job.update(status=3, last_success_age_seconds=0)
    del job["last_success_time"]
    assert "CRIT" in states(plugins, data)
    job["last_success_time"] = stamp(7200)
    assert "UNKNOWN" in states(plugins, data)


@pytest.mark.parametrize("hours,state", [(1,"OK"), (12,"WARN"), (24,"CRIT")])
def test_running(plugins, data, hours, state):
    data["jobs"][0].update(status=3, start_time=stamp(hours * 3600), runtime_seconds=0)
    assert states(plugins, data) == {"OK", state}
    assert "CRIT" in states(plugins, data, runtime_upper=("fixed", (1, 2)))


def test_discovery(plugins, data):
    check = plugins[0]
    data["jobs"][0]["job_name"] = "renamed"
    assert [s.item for s in check.discover_synology_active_backup_m365(data)] == ["Health", "17"]
    assert "CRIT" in states(plugins, data, "Health", expected_tasks="17, 18")
    assert states(plugins, data, "Health", expected_tasks="17") == {"OK"}
    data["jobs"].append(copy.deepcopy(data["jobs"][0]))
    assert "UNKNOWN" in states(plugins, data, "Health")
    assert states(plugins, data) == {"UNKNOWN"}
    data["jobs"].clear()
    assert states(plugins, data) == {"UNKNOWN"}
    assert "CRIT" in states(plugins, data, "Health", expected_tasks="17")


@pytest.mark.parametrize("age,state", [(0,"OK"), (900,"WARN"), (1800,"CRIT"), (-120,"UNKNOWN")])
def test_snapshot(plugins, data, age, state):
    data["health"]["collected_unix"] -= age
    data["collected_at"] = stamp(age)
    assert state in states(plugins, data, "Health")
    del data["health"]["collected_unix"]
    assert "UNKNOWN" in states(plugins, data, "Health")


def test_source_and_parse(plugins, data):
    data["sources"][0]["found"] = False
    assert "CRIT" in states(plugins, data, "Health")
    data["sources"] = []
    assert "CRIT" in states(plugins, data, "Health")
    for table in ([], [["bad"]], [["{}"]]):
        section = plugins[0].parse_synology_active_backup_m365(table)
        assert states(plugins, section, "Health") == {"UNKNOWN"}


@pytest.mark.parametrize("name", ["live_warning_unrelated_abb_missing", "live_m365_only_warning"])
def test_real_snapshots(plugins, name):
    payload = plugins[1]._validate_payload(fixture(name))
    data = plugins[0].parse_synology_active_backup_m365([[json.dumps(payload)]])
    plugins[0].time.time = lambda: data["health"]["collected_unix"]
    assert states(plugins, data, "Health") == {"OK"}
    assert states(plugins, data, "1") == {"WARN", "CRIT"}


def test_nil_jobs(plugins):
    data = fixture("empty")
    data["jobs"] = None
    assert plugins[1]._validate_payload(data)["jobs"] == []
    data["health"]["job_count"] = 1
    with pytest.raises(ValueError):
        plugins[1]._validate_payload(data)


@pytest.mark.parametrize("code", [301,302,307,401,403,500])
def test_errors(plugins, monkeypatch, code):
    agent = plugins[1]
    error = urllib.error.HTTPError("https://example.invalid", code, "", {}, None)
    opener = Mock()
    opener.open.side_effect = error
    monkeypatch.setattr(agent.urllib.request, "build_opener", lambda *args: opener)
    with pytest.raises(RuntimeError, match=str(code)):
        agent._fetch("example.invalid", 443, "dummy", 1)


def test_transport(plugins, monkeypatch, data):
    agent = plugins[1]
    for host in ("bad@host", "a?b", "http://host", "a/b", "x:443", " "):
        with pytest.raises(ValueError):
            agent._normalized_host(host)
    assert agent._normalized_host("::1") == "[::1]"
    opener = Mock()
    monkeypatch.setattr(agent.urllib.request, "build_opener", lambda *args: opener)
    for exc in (TimeoutError(), urllib.error.URLError("refused")):
        opener.open.side_effect = exc
        with pytest.raises(RuntimeError):
            agent._fetch("example.invalid", 443, "dummy", 1)
    opener.open.side_effect = None
    response = Mock(status=200)
    for raw in (b"{}", b"invalid", b"x" * (agent.MAX_RESPONSE_BYTES + 1)):
        response.read.return_value = raw
        opener.open.return_value = nullcontext(response)
        with pytest.raises((ValueError, RuntimeError)):
            agent._fetch("example.invalid", 443, "dummy", 1)
    response.read.return_value = json.dumps(data).encode()
    opener.open.return_value = nullcontext(response)
    assert agent._fetch("example.invalid", 443, "dummy", 1) == data
    assert opener.open.call_args.args[0].full_url == "https://example.invalid:443/api/v1/status"


def test_password_reference(plugins):
    ref = object()
    params = dict(api_host="example.invalid", api_port="443", api_token=ref, timeout="5")
    args = next(plugins[2]._agent_arguments(params, None)).command_arguments
    assert args[-2:] == ["--token-id", ref]
    assert "--protected-http" not in args
    params.update(ca_file="/etc/test.pem", protected_http=True)
    with pytest.raises(ValueError):
        next(plugins[2]._agent_arguments(params, None))


def test_unclassified_error_and_invalid_data_flag(plugins, data):
    data["health"].update(ok=False, collector_errors=["unclassified"])
    assert "WARN" in states(plugins, data, "Health")
    del data["jobs"][0]["has_data"]
    assert "UNKNOWN" in states(plugins, data)


@pytest.mark.parametrize("secret", ["reflected-value", 'test"quoted', "test\\backslash"])
@pytest.mark.parametrize("as_key", [False, True])
def test_reflected_credential(plugins, data, monkeypatch, secret, as_key):
    agent = plugins[1]
    opener = Mock()
    monkeypatch.setattr(agent.urllib.request, "build_opener", lambda *args: opener)
    response = Mock(status=200)
    if as_key:
        data["jobs"][0]["info"] = [{"prefix-" + secret: "value"}]
    else:
        data["jobs"][0]["job_name"] = "prefix-" + secret
    response.read.return_value = json.dumps(data).encode()
    opener.open.return_value = nullcontext(response)
    with pytest.raises(RuntimeError, match="credential"):
        agent._fetch("example.invalid", 443, secret, 1)


def test_readme_header_uses_line_terminator():
    readme = (ROOT / "README.md").read_text()
    assert r"printf 'Authorization: Bearer %s\n'" in readme
