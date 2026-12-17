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


def _names(title, description):
    """Match the collector's bounded inventory entries."""
    return List(title=Title(title), help_text=Help(description),
                element_template=String(title=Title("Identifier"),
                                        custom_validate=(LengthInRange(min_value=1, max_value=96),)),
                custom_validate=(LengthInRange(min_value=0, max_value=256),))


def _deployment():
    """Only matched Linux hosts get the narrowly scoped collector."""
    return Dictionary(elements={
        "enabled": DictElement(required=True, parameter_form=BooleanChoice(
            title=Title("Deploy the Linux collector"), prefill=DefaultValue(True),
            help_text=Help("Disable on this host to omit the plug-in and its nonsecret configuration."))),
        "interval": DictElement(required=True, parameter_form=_int(
            "Collection interval in seconds", 30, 10, 60,
            "Asynchronous collection. Choose a freshness limit above this interval and the poll delay.")),
        "directory": DictElement(required=True, parameter_form=String(
            title=Title("Current log directory"), prefill=DefaultValue("/opt/zeek/logs/current"),
            help_text=Help("Trusted absolute directory on a standalone sensor or cluster logger."),
            custom_validate=(LengthInRange(min_value=2, max_value=512),))),
        "expected_peers": DictElement(required=True, parameter_form=_names(
            "Expected peers", "Exact peer identifiers from stats.log. Leave empty for discovery only.")),
        "expected_captures": DictElement(required=True, parameter_form=_names(
            "Expected capture peers", "Require these peers and their live capture counters.")),
        "minimum_captures": DictElement(required=True, parameter_form=_int(
            "Minimum current capture sources", 0, 0, 256, "Set to the minimum number of live workers.")),
        "discover_logs": DictElement(required=True, parameter_form=BooleanChoice(
            title=Title("Discover log streams"), prefill=DefaultValue(True),
            help_text=Help("Only collect file size and modification time. Optional streams can be idle."))),
        "required_logs": DictElement(required=True, parameter_form=_names(
            "Required active log streams", "Use file stems such as conn or http. Missing logs alert.")),
        "telemetry": DictElement(required=True, parameter_form=BooleanChoice(
            title=Title("Collect process telemetry"), prefill=DefaultValue(False),
            help_text=Help("Requires telemetry.log with CPU counters, start time, RSS and open descriptors."))),
        "capture_loss": DictElement(required=True, parameter_form=BooleanChoice(
            title=Title("Evaluate TCP loss estimates"), prefill=DefaultValue(False),
            help_text=Help("Requires capture_loss.log and sufficient TCP traffic. Does not measure UDP loss."))),
    })


def _thresholds():
    """Override observation ages and thresholds independently of the Bakery."""
    return Dictionary(elements={
        "max_age": DictElement(required=True, parameter_form=_int(
            "Maximum age of the agent snapshot in seconds", 180, 30, 86400,
            "An expired agent sample reports UNKNOWN.")),
        "heartbeat": DictElement(required=True, parameter_form=_int(
            "Maximum age of a peer or capture in seconds", 660, 5, 86400,
            "Allow for the source interval, polling delay and clock skews.")),
        "process_age": DictElement(required=True, parameter_form=_int(
            "Maximum age of process telemetry in seconds", 180, 5, 86400,
            "Allow for the source interval, polling delay and clock skews.")),
        "loss_age": DictElement(required=True, parameter_form=_int(
            "Maximum age of the TCP loss estimate in seconds", 2100, 5, 86400,
            "Allow for the source interval, polling delay and clock skews.")),
        "min_acks": DictElement(required=True, parameter_form=_int(
            "Minimum number of TCP acknowledgments for a loss estimate", 10, 1, 10000000,
            "Smaller samples report UNKNOWN.")),
        "drops_warn": DictElement(required=True, parameter_form=_int(
            "Warning drop rate in basis points", 10, 0, 10000,
            "100 basis points equal one percent. Alert above this value. Warning must be lower than critical.")),
        "drops_crit": DictElement(required=True, parameter_form=_int(
            "Critical drop rate in basis points", 100, 1, 10000,
            "100 basis points equal one percent. Alert above this value. Warning must be lower than critical.")),
        "lag_warn": DictElement(required=True, parameter_form=_int(
            "Warning packet lag in milliseconds", 1000, 0, 86400000,
            "Alert above this value. Warning must be lower than critical.")),
        "lag_crit": DictElement(required=True, parameter_form=_int(
            "Critical packet lag in milliseconds", 5000, 1, 86400000,
            "Alert above this value. Warning must be lower than critical.")),
        "tcp_warn": DictElement(required=True, parameter_form=_int(
            "Warning estimated TCP loss in basis points", 100, 0, 10000,
            "100 basis points equal one percent. Alert above this value. Warning must be lower than critical.")),
        "tcp_crit": DictElement(required=True, parameter_form=_int(
            "Critical estimated TCP loss in basis points", 500, 1, 10000,
            "100 basis points equal one percent. Alert above this value. Warning must be lower than critical.")),
        "cpu_warn": DictElement(required=True, parameter_form=_int(
            "Warning process CPU in percent of one core", 85, 0, 100000,
            "Alert above this value. Warning must be lower than critical.")),
        "cpu_crit": DictElement(required=True, parameter_form=_int(
            "Critical process CPU in percent of one core", 98, 1, 100000,
            "Alert above this value. Warning must be lower than critical.")),
        "log_warn": DictElement(required=True, parameter_form=_int(
            "Warning required log age in seconds", 600, 0, 604800,
            "Alert above this value. Warning must be lower than critical.")),
        "log_crit": DictElement(required=True, parameter_form=_int(
            "Critical required log age in seconds", 1800, 1, 604800,
            "Alert above this value. Warning must be lower than critical.")),
    })


rule_spec_zeek_monitor_bakery = AgentConfig(
    name="zeek_monitor", title=Title("Zeek standalone and cluster collector (Linux)"),
    topic=Topic.APPLICATIONS, parameter_form=_deployment,
)

rule_spec_zeek_monitor_parameters = CheckParameters(
    name="zeek_monitor", title=Title("Zeek standalone and cluster thresholds"),
    topic=Topic.APPLICATIONS, condition=HostCondition(), parameter_form=_thresholds,
)
