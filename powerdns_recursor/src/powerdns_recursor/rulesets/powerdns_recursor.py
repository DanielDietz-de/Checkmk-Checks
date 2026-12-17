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
        "port": DictElement(required=True, parameter_form=_int("Local HTTP API port", 8082, 1024, 65535, "Only the IPv4 loopback address is contacted. Provide the API key separately on the monitored host.")),
        "required_zones": DictElement(required=False, parameter_form=List(title=Title("Required RPZ names"), help_text=Help("Optional additional baselines. All zones reported by the resolver are discovered automatically."),
            element_template=String(title=Title("Required identifier"), custom_validate=(LengthInRange(min_value=1, max_value=160),)),
            custom_validate=(LengthInRange(min_value=0, max_value=512),))),
    })


def _thresholds():
    """Set central limits. Warning levels must stay below critical levels."""
    return Dictionary(elements={
        "max_age": DictElement(required=True, parameter_form=_int(
            "Maximum sample age in seconds", 180, 30, 86400,
            "Older observations return UNKNOWN.")),
    })


rule_spec_powerdns_recursor_bakery = AgentConfig(
    name="powerdns_recursor", title=Title("PowerDNS Recursor and RPZ collector (Linux)"),
    topic=Topic.APPLICATIONS, parameter_form=_deployment,
)

rule_spec_powerdns_recursor_parameters = CheckParameters(
    name="powerdns_recursor", title=Title("PowerDNS Recursor and RPZ thresholds"),
    topic=Topic.APPLICATIONS, condition=HostCondition(), parameter_form=_thresholds,
)
