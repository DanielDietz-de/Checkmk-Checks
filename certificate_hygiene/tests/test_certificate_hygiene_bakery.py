"""Verify Bakery scope, resource profiles, scheduling and safe generated artifacts.

Tests use reversible API doubles for artifact inspection and import the actual
Linux configuration validator without running a filesystem scan. Native API
construction and installed source paths are additionally tested in Checkmk CI.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).parents[1]
BAKERY = ROOT / "src/lib/python3/cmk/base/cee/plugins/bakery/certificate_hygiene.py"


class Artifact:
    """Retain public artifact constructor fields for assertions."""

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


@pytest.fixture
def bakery(monkeypatch):
    """Load Bakery behind isolated relative-import modules, restored after each test."""
    package = "certificate_hygiene_bakery_test"
    for name in (package, package + ".bakery_api", package + ".bakery_api.v1"):
        module = ModuleType(name)
        module.__path__ = []
        monkeypatch.setitem(sys.modules, name, module)
    api = sys.modules[package + ".bakery_api.v1"]
    api.OS = SimpleNamespace(LINUX="linux", WINDOWS="windows")
    for name in ("Plugin", "PluginConfig", "SystemBinary", "WindowsConfigItems"):
        setattr(api, name, type(name, (Artifact,), {}))
    registrations = []
    api.register = SimpleNamespace(bakery_plugin=lambda **kwargs: registrations.append(kwargs))
    spec = importlib.util.spec_from_file_location(package + ".certificate_hygiene", BAKERY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.test_api = api
    module.test_registrations = registrations
    return module


@pytest.fixture
def collector():
    """Import the real protected-JSON validator without executing collection."""
    path = ROOT / "src/agents/plugins/mk_certificate_hygiene"
    loader = importlib.machinery.SourceFileLoader("hygiene_bakery_collector_contract", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_registration_and_disabled_rule_produce_no_artifacts(bakery):
    registration, = bakery.test_registrations
    assert registration["name"] == "certificate_hygiene"
    assert registration["files_function"] is bakery.get_certificate_hygiene_files
    assert list(bakery.get_certificate_hygiene_files({"enabled": False})) == []
    assert list(bakery.get_certificate_hygiene_windows_config({"enabled": False})) == []


@pytest.mark.parametrize("profile,seconds,reads,files,candidates", [
    ("standard", 300, 1073741824, 500000, 1000),
    ("large", 1800, 8589934592, 2000000, 5000),
])
def test_profiles_are_valid_collector_configs(bakery, collector, profile, seconds, reads, files, candidates):
    config = bakery.normalize_config({"profile": profile})
    assert config["interval"] == 86400
    assert config["timeout"] == seconds + 60
    assert collector.validate_config(config["linux"]) == config["linux"]
    for platform in ("linux", "windows"):
        actual = config[platform]
        assert actual["max_seconds"] == seconds
        assert actual["max_read_bytes"] == reads
        assert actual["max_files"] == files
        assert actual["max_candidates"] == candidates
        assert actual["use_index_hints"] is False
    assert config["linux"]["roots"] == "auto"
    assert config["windows"]["roots"] is None


def test_explicit_overrides_preserve_other_large_values_and_extend_watchdog(bakery, collector):
    config = bakery.normalize_config({
        "profile": "large",
        "budgets": {"max_seconds": 7200, "max_read_bytes": 68719476736, "max_files": 10000000},
        "use_index_hints": True,
    })
    assert config["timeout"] == 7260
    assert config["linux"]["max_candidates"] == 5000
    assert config["windows"]["max_read_bytes"] == 68719476736
    assert collector.validate_config(config["linux"])["use_index_hints"] is True


def test_declared_scope_is_literal_normalized_and_os_specific(bakery):
    config = bakery.normalize_config({
        "linux": {
            "roots": ["/srv/tls/", "/srv/tls"],
            "excluded_paths": ["/srv/tls/archive"],
            "known_used_files": [{"path": "/srv/tls/leaf.key", "purpose": "HTTPS"}],
            "allowed_group_ids": [0, 200],
        },
        "windows": {
            "roots": ["C:\\Data\\TLS", "c:\\data\\tls"],
            "excluded_paths": ["C:\\Data\\TLS\\Archive"],
            "known_used_files": [{"path": "C:\\Data\\TLS\\leaf.pfx", "purpose": "HTTPS"}],
            "trusted_sids": ["S-1-5-21-1-2-3-1001"],
        },
    })
    assert config["linux"]["roots"] == ["/srv/tls"]
    assert config["linux"]["excluded_paths"] == ["/srv/tls/archive"]
    assert config["windows"]["roots"] == ["C:\\Data\\TLS"]
    assert "S-1-5-18" in config["windows"]["trusted_sids"]
    assert "S-1-5-21-1-2-3-1001" in config["windows"]["trusted_sids"]


@pytest.mark.parametrize("conf", [
    None, [], {"unknown": 1}, {"enabled": "true"}, {"profile": "automatic"},
    {"budgets": {"max_seconds": True}}, {"budgets": {"max_seconds": 7201}},
    {"budgets": {"max_seconds": "300"}}, {"budgets": {"max_seconds": 1.5}},
    {"budgets": {"max_read_bytes": 68719476737}}, {"budgets": {"unbounded": True}},
    {"budgets": {"max_files": 10000001}}, {"budgets": {"max_candidates": 5001}},
    {"interval": 360}, {"interval": 86401}, {"profile": "large", "interval": 1860},
    {"use_index_hints": "yes"},
    {"linux": {"roots": []}}, {"windows": {"roots": []}},
    {"linux": {"roots": ["/etc/../root"]}}, {"linux": {"roots": ["relative"]}},
    {"linux": {"excluded_paths": ["/"]}}, {"linux": {"roots": ["/etc\n"]}},
    {"linux": {"allowed_group_ids": [True]}}, {"linux": {"allowed_group_ids": [-1]}},
    {"windows": {"roots": ["\\\\server\\share"]}},
    {"windows": {"roots": ["C:\\keys\\export.pfx:secret"]}},
    {"windows": {"roots": ["C:\\..\\keys"]}},
    {"windows": {"trusted_sids": ["S-1-1-0"]}},
    {"windows": {"trusted_sids": ["S-1-5-11"]}},
    {"windows": {"trusted_sids": ["not-a-sid"]}},
    {"windows": {"trusted_sids": ["S-1-5-4294967296"]}},
    {"windows": {"trusted_sids": ["S-1-281474976710656-1"]}},
    {"windows": {"trusted_sids": [f"S-1-5-21-1-2-3-{i}" for i in range(64)]}},
    {"windows": {"max_file_size": 2097153}},
    {"windows": {"content_scan_bytes": 65537}},
    {"linux": {"max_file_size": 8388609}},
    {"linux": {"content_scan_bytes": 1048577}},
    {"linux": {"max_file_size": 1024, "content_scan_bytes": 2048}},
    {"linux": {"known_used_files": [{"path": "/a", "purpose": ""}]}},
    {"linux": {"known_used_files": [{"path": "/a", "purpose": "x", "approved": True}]}},
    {"windows": {"known_used_files": [
        {"path": "C:\\Keys\\a.key", "purpose": "x"},
        {"path": "c:\\keys\\A.key", "purpose": "y"},
    ]}},
])
def test_invalid_saved_rules_fail_before_any_artifact_is_yielded(bakery, conf):
    with pytest.raises(ValueError):
        next(bakery.get_certificate_hygiene_files(conf))


def test_config_output_cannot_exceed_collector_protected_file_bound(bakery):
    uses = [{"path": "/srv/" + str(i) + "/" + "x" * 100, "purpose": "y" * 160}
            for i in range(300)]
    with pytest.raises(ValueError, match="64 KiB"):
        list(bakery.get_certificate_hygiene_files({"linux": {"known_used_files": uses}}))


def test_files_include_only_one_windows_executable_plugin_and_plain_json(bakery):
    files = list(bakery.get_certificate_hygiene_files({"profile": "large"}))
    assert len(files) == 5
    plugins = [item for item in files if isinstance(item, bakery.test_api.Plugin)]
    assert [(item.base_os, item.source) for item in plugins] == [
        ("linux", Path("mk_certificate_hygiene")),
        ("windows", Path("mk_certificate_hygiene.cmd")),
    ]
    windows = plugins[1]
    assert (windows.interval, windows.timeout, windows.retry_count) == (86400, 1860, 0)
    payload, = [item for item in files if isinstance(item, bakery.test_api.SystemBinary)]
    assert payload.source == Path("plugins/mk_certificate_hygiene.ps1")
    assert payload.target == Path("mk_certificate_hygiene.ps1")
    configs = [item for item in files if isinstance(item, bakery.test_api.PluginConfig)]
    assert {item.target.name for item in configs} == {
        "certificate_hygiene.json", "certificate_hygiene.windows.json",
    }
    for item in configs:
        assert item.include_header is False
        config = json.loads("\n".join(item.lines))
        assert config["max_read_bytes"] == 8589934592
        assert "profile" not in config and "enabled" not in config


def test_windows_migration_suppression_merges_only_legacy_plugin_entry(bakery):
    artifact, = bakery.get_certificate_hygiene_windows_config({})
    assert isinstance(artifact, bakery.test_api.WindowsConfigItems)
    assert artifact.path == ["plugins", "execution"]
    assert artifact.content == [{"pattern": "mk_certificate_hygiene.ps1", "run": False}]


def test_documented_v1_source_resolution_finds_each_packaged_executable(bakery):
    for item in bakery.get_certificate_hygiene_files({}):
        if isinstance(item, bakery.test_api.Plugin):
            prefix = "windows/plugins" if item.base_os == "windows" else "plugins"
        elif isinstance(item, bakery.test_api.SystemBinary):
            prefix = "windows" if item.base_os == "windows" else ""
        else:
            continue
        assert (ROOT / "src/agents" / prefix / item.source).is_file()


class Form:
    """Expose declarative form fields without mutating public API modules globally."""

    def __init__(self, *args, **kwargs):
        self.args = args
        self.__dict__.update(kwargs)


@pytest.fixture
def rules(monkeypatch):
    """Import the separate deployment form with reversible Rulesets API doubles."""
    for name in (
        "cmk", "cmk.rulesets", "cmk.rulesets.v1",
        "cmk.rulesets.v1.form_specs", "cmk.rulesets.v1.form_specs.validators",
        "cmk.rulesets.v1.rule_specs",
    ):
        module = ModuleType(name)
        module.__path__ = []
        monkeypatch.setitem(sys.modules, name, module)
    api = sys.modules["cmk.rulesets.v1"]
    api.Help = str
    api.Title = str
    forms = sys.modules["cmk.rulesets.v1.form_specs"]
    for name in ("BooleanChoice", "DictElement", "Dictionary", "Integer", "List",
                 "SingleChoice", "SingleChoiceElement", "String"):
        setattr(forms, name, Form)
    forms.DefaultValue = lambda value: SimpleNamespace(value=value)
    validators = sys.modules["cmk.rulesets.v1.form_specs.validators"]
    validators.LengthInRange = Form
    validators.NumberInRange = Form
    specs = sys.modules["cmk.rulesets.v1.rule_specs"]
    specs.AgentConfig = Form
    specs.Topic = SimpleNamespace(APPLICATIONS="applications")
    path = ROOT / "src/certificate_hygiene/rulesets/bakery.py"
    spec = importlib.util.spec_from_file_location("certificate_hygiene_bakery_rules_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_rules_expose_host_bakery_configuration_separately_from_approvals(rules):
    assert rules.rule_spec_certificate_hygiene_bakery.name == "certificate_hygiene"
    form = rules._form()
    assert set(form.elements) == {
        "enabled", "profile", "interval", "budgets", "use_index_hints", "linux", "windows",
    }
    assert form.elements["profile"].parameter_form.prefill.value == "standard"
    assert form.elements["interval"].parameter_form.prefill.value == 86400
    assert "approved_files" not in form.elements


def test_form_budget_ranges_and_defaults_match_bakery_validation(rules, bakery):
    for name, element in rules._budgets().elements.items():
        field = element.parameter_form
        assert field.prefill.value == bakery._PROFILES["standard"][name]
        bound, = field.custom_validate
        assert (bound.min_value, bound.max_value) == bakery._BUDGET_LIMITS[name]
        assert not getattr(element, "required", False)


@pytest.mark.parametrize("platform,file_max,prefix_max", [
    ("linux", 8388608, 1048576), ("windows", 2097152, 65536),
])
def test_platform_form_prefix_and_file_limits_match_actual_normalization(
        rules, bakery, platform, file_max, prefix_max):
    elements = rules._platform_form(platform).elements
    for field, value in (("max_file_size", file_max), ("content_scan_bytes", prefix_max)):
        limit, = elements[field].parameter_form.custom_validate
        assert limit.max_value == value
    conf = bakery.normalize_config({
        platform: {"max_file_size": file_max, "content_scan_bytes": prefix_max},
    })
    assert conf[platform]["max_file_size"] == file_max
    assert conf[platform]["content_scan_bytes"] == prefix_max


def test_optional_empty_lists_have_no_lower_length_bound_for_checkmk_24(rules):
    for platform in ("linux", "windows"):
        form = rules._platform_form(platform)
        for key in ("excluded_paths", "known_used_files",
                    "allowed_group_ids" if platform == "linux" else "trusted_sids"):
            bounds = form.elements[key].parameter_form.custom_validate
            assert all(getattr(bound, "min_value", None) is None for bound in bounds)
        roots, = form.elements["roots"].parameter_form.custom_validate
        assert roots.min_value == 1


def test_checkmk_24_framework_match_marker_is_accepted_without_mutation(bakery):
    rule = {"profile": "large", "cmk-match-type": "dict"}
    config = bakery.normalize_config(rule)
    assert config == bakery.normalize_config({"profile": "large"})
    assert rule == {"profile": "large", "cmk-match-type": "dict"}
    for artifact in bakery.get_certificate_hygiene_files(rule):
        if isinstance(artifact, bakery.test_api.PluginConfig):
            assert "cmk-match-type" not in json.loads("\n".join(artifact.lines))


@pytest.mark.parametrize("marker", [None, "first", "list", True, {}, []])
def test_framework_marker_does_not_weaken_unknown_or_invalid_config_guards(bakery, marker):
    with pytest.raises(ValueError):
        list(bakery.get_certificate_hygiene_files({"cmk-match-type": marker}))
    with pytest.raises(ValueError):
        list(bakery.get_certificate_hygiene_files({"cmk-match-type": "dict", "unrecognized": 1}))
