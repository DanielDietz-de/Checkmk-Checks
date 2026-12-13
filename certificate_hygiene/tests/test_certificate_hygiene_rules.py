"""Verify bounded central policy forms and accountable exact-file exceptions.

The public ruleset API doubles are local to each test. Saved-value semantics
and risk decisions are exercised by test_certificate_hygiene_check.py.
"""

import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest


class Form:
    """Retain constructor arguments needed to inspect the declarative schema."""

    def __init__(self, *args, **kwargs):
        self.args = args
        for key, value in kwargs.items():
            setattr(self, key, value)


class DefaultValue:
    """Expose the public form prefill value without importing a Checkmk site."""

    def __init__(self, value):
        self.value = value


@pytest.fixture
def rules(monkeypatch):
    """Import rules with fully reversible public API stubs."""
    for name in ("cmk", "cmk.rulesets", "cmk.rulesets.v1",
                 "cmk.rulesets.v1.form_specs", "cmk.rulesets.v1.form_specs.validators",
                 "cmk.rulesets.v1.rule_specs"):
        module = ModuleType(name)
        module.__path__ = []
        monkeypatch.setitem(sys.modules, name, module)
    api = sys.modules["cmk.rulesets.v1"]
    api.Help = str
    api.Title = str
    forms = sys.modules["cmk.rulesets.v1.form_specs"]
    for name in ("BooleanChoice", "DictElement", "Dictionary", "Integer", "List", "String"):
        setattr(forms, name, Form)
    forms.DefaultValue = DefaultValue
    validators = sys.modules["cmk.rulesets.v1.form_specs.validators"]
    validators.LengthInRange = Form
    validators.NumberInRange = Form
    specs = sys.modules["cmk.rulesets.v1.rule_specs"]
    specs.CheckParameters = Form
    specs.HostCondition = Form
    specs.Topic = SimpleNamespace(APPLICATIONS="applications")
    path = Path(__file__).parents[1] / "src/certificate_hygiene/rulesets/certificate_hygiene.py"
    spec = importlib.util.spec_from_file_location("certificate_hygiene_rules_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_registration_uses_one_host_conditioned_central_policy(rules):
    registration = rules.rule_spec_certificate_hygiene
    assert registration.name == "certificate_hygiene"
    assert registration.parameter_form is rules._form
    assert registration.condition is not None
    assert registration.topic == "applications"


@pytest.mark.parametrize("name,default,minimum,maximum", [
    ("max_age", 93600, 60, 604800),
    ("minimum_rsa_bits", 2048, 2048, 16384),
    ("expiry_warning_days", 30, 0, 3650),
    ("expiry_critical_days", 7, 0, 3650),
    ("max_details", 40, 1, 200),
])
def test_central_threshold_defaults_and_limits(rules, name, default, minimum, maximum):
    form = rules._form().elements[name].parameter_form
    assert form.prefill.value == default
    bounds = form.custom_validate[0]
    assert (bounds.min_value, bounds.max_value) == (minimum, maximum)


def test_public_certificate_assignment_noise_is_opt_in(rules):
    form = rules._form().elements["warn_unassigned_public"].parameter_form
    assert form.prefill.value is False


def test_approval_list_is_bounded_and_exposes_only_exact_file_exceptions(rules):
    form = rules._form().elements["approved_files"].parameter_form
    bounds = form.custom_validate[0]
    assert (bounds.min_value, bounds.max_value) == (0, 1000)
    assert set(form.element_template.elements) == {
        "path", "sha256", "expires", "owner", "reason", "allow_ca_key", "allow_duplicate",
    }


@pytest.mark.parametrize("name,maximum", [
    ("path", 4096), ("sha256", 64), ("expires", 10), ("owner", 512), ("reason", 512),
])
def test_approval_requires_identity_digest_expiry_and_accountability(rules, name, maximum):
    element = rules._approval().elements[name]
    assert element.required is True
    bounds = element.parameter_form.custom_validate[0]
    assert (bounds.min_value, bounds.max_value) == (1, maximum)


@pytest.mark.parametrize("name", ["allow_ca_key", "allow_duplicate"])
def test_additional_sensitive_roles_are_never_granted_by_default(rules, name):
    form = rules._approval().elements[name].parameter_form
    assert form.prefill.value is False
