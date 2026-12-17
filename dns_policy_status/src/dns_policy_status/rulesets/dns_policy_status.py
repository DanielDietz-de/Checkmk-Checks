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
        "report": DictElement(required=True, parameter_form=String(title=Title("Independent status report"), help_text=Help("Absolute local path to the protected JSON report. This plug-in never writes policies."), prefill=DefaultValue("/run/dns-policy/health.json"), custom_validate=(LengthInRange(min_value=1, max_value=512),))),
        "minimum_nodes": DictElement(required=True, parameter_form=_int("Minimum verified resolvers", 1, 1, 1024, "The service becomes critical if the producer reports a smaller population.")),
        "required_nodes": DictElement(required=False, parameter_form=List(title=Title("Required node names"), help_text=Help("Optional fixed baseline. Require individual evidence for each listed node."),
            element_template=String(title=Title("Required identifier"), custom_validate=(LengthInRange(min_value=1, max_value=160),)),
            custom_validate=(LengthInRange(min_value=0, max_value=512),))),
    })


def _thresholds():
    """Set central limits. Warning levels must stay below critical levels."""
    return Dictionary(elements={
        "max_age": DictElement(required=True, parameter_form=_int(
            "Maximum sample age in seconds", 180, 30, 86400,
            "Older observations return UNKNOWN.")),
        "report_age": DictElement(required=True, parameter_form=_int(
            "Maximum report age in seconds", 120, 10, 3600,
            "Older observations return UNKNOWN.")),
        "probe_age": DictElement(required=True, parameter_form=_int(
            "Maximum proof age in seconds", 1800, 10, 86400,
            "Older observations return UNKNOWN.")),
        "delay_warn": DictElement(required=True, parameter_form=_int(
            "Warning delay in seconds", 15, 0, 3600,
            "Only values above the limit alert. The warning limit must be lower than critical.")),
        "delay_crit": DictElement(required=True, parameter_form=_int(
            "Critical delay in seconds", 30, 0, 3600,
            "Only values above the limit alert. The warning limit must be lower than critical.")),
    })


rule_spec_dns_policy_status_bakery = AgentConfig(
    name="dns_policy_status", title=Title("DNS policy writer and enforcement collector (Linux)"),
    topic=Topic.APPLICATIONS, parameter_form=_deployment,
)

rule_spec_dns_policy_status_parameters = CheckParameters(
    name="dns_policy_status", title=Title("DNS policy writer and enforcement thresholds"),
    topic=Topic.APPLICATIONS, condition=HostCondition(), parameter_form=_thresholds,
)
