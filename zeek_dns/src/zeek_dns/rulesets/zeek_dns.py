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
        "dns": DictElement(required=True, parameter_form=String(title=Title("Zeek DNS log"), help_text=Help("Absolute path to the standalone DNS log in JSON Lines format."), prefill=DefaultValue("/opt/zeek/logs/current/dns.log"), custom_validate=(LengthInRange(min_value=1, max_value=512),))),
        "stats": DictElement(required=False, parameter_form=String(title=Title("Zeek statistics log"), help_text=Help("Optional standalone JSON statistics log. Omit for cluster loggers or when using zeek_monitor."), prefill=DefaultValue("/opt/zeek/logs/current/stats.log"), custom_validate=(LengthInRange(min_value=1, max_value=512),))),
        "paths": DictElement(required=True, parameter_form=List(title=Title("Observed client paths"), help_text=Help("Add one record for each authorized client and resolver pair. Use the same zone and address as the DNS probe."),
            element_template=Dictionary(elements={
                "name": DictElement(required=True, parameter_form=String(title=Title("Stable service item"), help_text=Help("Use a unique short identifier without spaces. Changing it creates a different service."), custom_validate=(LengthInRange(min_value=1, max_value=160),))),
                "server": DictElement(required=True, parameter_form=String(title=Title("Resolver IPv4"), help_text=Help("Literal address only. The content probe only contacts explicitly authorized private or loopback IPv4 destinations on port 53."), custom_validate=(LengthInRange(min_value=1, max_value=160),))),
                "zone": DictElement(required=True, parameter_form=String(title=Title("Controlled canary zone"), help_text=Help("A delegated or privately hosted test zone under your control. Never use an unrelated public domain."), custom_validate=(LengthInRange(min_value=1, max_value=160),))),
                "answer": DictElement(required=True, parameter_form=String(title=Title("Expected A record"), help_text=Help("Exact IPv4 address returned by the positive control names."), custom_validate=(LengthInRange(min_value=1, max_value=160),))),
                "client": DictElement(required=True, parameter_form=String(title=Title("Observed client IPv4"), help_text=Help("Address as visible on the sensor before any DNS forwarding."), custom_validate=(LengthInRange(min_value=1, max_value=160),))),
            }),
            custom_validate=(LengthInRange(min_value=1, max_value=64),))),
    })


def _thresholds():
    """Set central limits. Warning levels must stay below critical levels."""
    return Dictionary(elements={
        "max_age": DictElement(required=True, parameter_form=_int(
            "Maximum sample age in seconds", 180, 30, 86400,
            "Older observations return UNKNOWN.")),
        "drops_warn": DictElement(required=True, parameter_form=_int(
            "Warning drop rate in basis points", 10, 0, 10000,
            "100 basis points equal one percent. Only values above the limit alert. The warning limit must be lower than critical.")),
        "drops_crit": DictElement(required=True, parameter_form=_int(
            "Critical drop rate in basis points", 100, 0, 10000,
            "100 basis points equal one percent. Only values above the limit alert. The warning limit must be lower than critical.")),
        "proof_warn": DictElement(required=True, parameter_form=_int(
            "Warning canary age in seconds", 90, 1, 86400,
            "Only values above the limit alert. The warning limit must be lower than critical.")),
        "proof_crit": DictElement(required=True, parameter_form=_int(
            "Critical canary age in seconds", 180, 1, 86400,
            "Only values above the limit alert. The warning limit must be lower than critical.")),
    })


rule_spec_zeek_dns_bakery = AgentConfig(
    name="zeek_dns", title=Title("Zeek DNS sensor health collector (Linux)"),
    topic=Topic.APPLICATIONS, parameter_form=_deployment,
)

rule_spec_zeek_dns_parameters = CheckParameters(
    name="zeek_dns", title=Title("Zeek DNS sensor health thresholds"),
    topic=Topic.APPLICATIONS, condition=HostCondition(), parameter_form=_thresholds,
)
