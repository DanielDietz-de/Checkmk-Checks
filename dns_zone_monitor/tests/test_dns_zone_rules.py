"""Check external-mode defaults and the independent query/collection contract."""

import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest


class Form:
    def __init__(self, *args, **kwargs):
        self.args = args
        for key, value in kwargs.items():
            setattr(self, key, value)


class DefaultValue:
    def __init__(self, value):
        self.value = value


@pytest.fixture
def rules(monkeypatch):
    for name in ("cmk", "cmk.rulesets", "cmk.rulesets.v1", "cmk.rulesets.v1.form_specs",
                 "cmk.rulesets.v1.form_specs.validators", "cmk.rulesets.v1.rule_specs"):
        value = ModuleType(name)
        value.__path__ = []
        monkeypatch.setitem(sys.modules, name, value)
    api = sys.modules["cmk.rulesets.v1"]
    api.Help = str
    api.Title = str
    forms = sys.modules["cmk.rulesets.v1.form_specs"]
    for name in ("BooleanChoice", "DictElement", "Dictionary", "Float", "Integer", "List",
                 "SingleChoice", "SingleChoiceElement", "String"):
        setattr(forms, name, Form)
    forms.DefaultValue = DefaultValue
    validators = sys.modules["cmk.rulesets.v1.form_specs.validators"]
    validators.LengthInRange = Form
    validators.NumberInRange = Form
    specs = sys.modules["cmk.rulesets.v1.rule_specs"]
    specs.SpecialAgent = Form
    specs.Topic = SimpleNamespace(NETWORKING="networking")
    path = Path(__file__).parents[1] / "src/dns_zone_monitor/rulesets/special_agent.py"
    spec = importlib.util.spec_from_file_location("dns_zone_monitor_rules", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_external_mode_and_queries_are_the_default_without_axfr(rules):
    elements = rules._zone().elements
    assert elements["mode"].parameter_form.prefill.value == "external"
    assert elements["mode"].required is True
    assert not getattr(elements["sources"], "required", False)
    assert not getattr(elements["query_servers"], "required", False)
    assert elements["discover_authorities"].parameter_form.prefill.value is True
    assert elements["resolution_limit"].parameter_form.prefill.value == 20000
    assert elements["resolution_limit"].parameter_form.custom_validate[0].min_value == 1


def test_time_and_query_limits_are_independent_and_bounded(rules):
    elements = rules._zone().elements
    for name, default, minimum, maximum in (
        ("query_budget", 45, 5, 300),
        ("collect_budget", 8, 1, 60),
        ("query_timeout", 2.0, 0.2, 10.0),
    ):
        form = elements[name].parameter_form
        assert form.prefill.value == default
        validator = form.custom_validate[0]
        assert (validator.min_value, validator.max_value) == (minimum, maximum)
    assert elements["sources"].parameter_form.custom_validate[0].max_value == 8
    assert elements["query_servers"].parameter_form.custom_validate[0].max_value == 16


def test_only_key_reference_no_provider_api_prerequisite(rules):
    elements = rules._zone().elements
    assert "key" in elements
    assert not any(name in elements for name in ("password", "api_key", "api_url", "provider"))
    assert rules.rule_spec_dns_zone_monitor.name == "dns_zone_monitor"
    assert rules._form().elements["zones"].parameter_form.custom_validate[0].max_value == 16


def test_security_changes_are_critical_by_default(rules):
    form = rules._zone().elements["change_state"].parameter_form
    assert form.prefill.value == "critical"
    assert {element.name for element in form.elements} == {"warning", "critical"}


def test_native_setup_discovery_and_explicit_token_approval(rules):
    elements = rules._zone().elements
    assert elements["initial_discovery"].parameter_form.prefill.value is True
    assert elements["discovery_ct"].parameter_form.prefill.value is False
    assert elements["allow_partial_baseline"].parameter_form.prefill.value is False
    for name in ("discovery_request", "reference_file", "baseline_approval", "delegation_approval"):
        assert not getattr(elements[name], "required", False)


def test_transport_and_transfer_choices_preserve_existing_rules(rules):
    fields = rules._zone().elements
    for key, default, values in (
        ("transport_policy", "strict", {"strict", "ipv4", "ipv6", "best_effort"}),
        ("transfer_policy", "legacy", {"legacy", "required", "optional", "disabled"}),
    ):
        assert fields[key].parameter_form.prefill.value == default
        assert {v.name for v in fields[key].parameter_form.elements} == values
