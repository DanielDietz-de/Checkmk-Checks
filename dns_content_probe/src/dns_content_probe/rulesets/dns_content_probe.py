"""Expose host-scoped Linux Bakery choices and independent monitoring thresholds.

Do not collect secrets in rules or bake them into distributable packages.
Changes to check parameters take effect on the site without a new agent.
"""
from cmk.rulesets.v1 import Help, Title
from cmk.rulesets.v1.form_specs import (
    BooleanChoice, DefaultValue, DictElement, Dictionary, Integer, List, String,
)
from cmk.rulesets.v1.form_specs.validators import LengthInRange, NumberInRange
from cmk.rulesets.v1.rule_specs import AgentConfig, CheckParameters, HostCondition, Topic


def _int(title, default, low, high, help_text):
    """Provide documented units, defaults and closed bounds in Setup."""
    return Integer(title=Title(title), help_text=Help(help_text), prefill=DefaultValue(default),
                   custom_validate=(NumberInRange(min_value=low, max_value=high),))


def _deployment():
    """Only matched Linux hosts get the narrowly scoped collector."""
    return Dictionary(elements={
        "enabled": DictElement(required=True, parameter_form=BooleanChoice(
            title=Title("Deploy the Linux collector"), prefill=DefaultValue(True),
            help_text=Help("Disable on this host to omit the plug-in and its nonsecret configuration."))),
        "interval": DictElement(required=True, parameter_form=_int(
            "Collection interval in seconds", 30, 10, 60,
            "Asynchronous collection. Choose a freshness limit above this interval and the poll delay.")),
        "targets": DictElement(required=True, parameter_form=List(title=Title("Controlled DNS targets"), help_text=Help("One to four private resolvers per probe host. Each target receives eight queries per execution."),
            element_template=Dictionary(elements={
                "name": DictElement(required=True, parameter_form=String(title=Title("Stable service item"), help_text=Help("Use a unique short identifier without spaces. Changing it creates a different service."), custom_validate=(LengthInRange(min_value=1, max_value=160),))),
                "server": DictElement(required=True, parameter_form=String(title=Title("Resolver IPv4"), help_text=Help("Literal address only. The content probe only contacts explicitly authorized private or loopback IPv4 destinations on port 53."), custom_validate=(LengthInRange(min_value=1, max_value=160),))),
                "zone": DictElement(required=True, parameter_form=String(title=Title("Controlled canary zone"), help_text=Help("A delegated or privately hosted test zone under your control. Never use an unrelated public domain."), custom_validate=(LengthInRange(min_value=1, max_value=160),))),
                "answer": DictElement(required=True, parameter_form=String(title=Title("Expected A record"), help_text=Help("Exact IPv4 address returned by the positive control names."), custom_validate=(LengthInRange(min_value=1, max_value=160),))),
                "blocked": DictElement(required=True, parameter_form=BooleanChoice(title=Title("Expect the signal branch to be blocked"), help_text=Help("Enable only when the policy should return NXDOMAIN for the signal name."), prefill=DefaultValue(False))),
            }),
            custom_validate=(LengthInRange(min_value=1, max_value=4),))),
    })


def _thresholds():
    """Set central limits. Warning levels must stay below critical levels."""
    return Dictionary(elements={
        "max_age": DictElement(required=True, parameter_form=_int(
            "Maximum sample age in seconds", 180, 30, 86400,
            "Older observations return UNKNOWN.")),
        "latency_warn": DictElement(required=True, parameter_form=_int(
            "Warning latency in milliseconds", 500, 0, 5000,
            "Only values above the limit alert. The warning limit must be lower than critical.")),
        "latency_crit": DictElement(required=True, parameter_form=_int(
            "Critical latency in milliseconds", 1000, 0, 5000,
            "Only values above the limit alert. The warning limit must be lower than critical.")),
    })


rule_spec_dns_content_probe_bakery = AgentConfig(
    name="dns_content_probe", title=Title("DNS response content probe collector (Linux)"),
    topic=Topic.APPLICATIONS, parameter_form=_deployment,
)

rule_spec_dns_content_probe_parameters = CheckParameters(
    name="dns_content_probe", title=Title("DNS response content probe thresholds"),
    topic=Topic.APPLICATIONS, condition=HostCondition(), parameter_form=_thresholds,
)
