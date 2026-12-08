"""Configure authoritative DNS zones and independent alert policies in Setup."""

from cmk.rulesets.v1 import Help, Title
from cmk.rulesets.v1.form_specs import DefaultValue, DictElement, Dictionary, Integer, List, String
from cmk.rulesets.v1.form_specs.validators import LengthInRange, NumberInRange
from cmk.rulesets.v1.rule_specs import SpecialAgent, Topic


def _string(title, help_text):
    return String(title=Title(title), help_text=Help(help_text),
                  custom_validate=(LengthInRange(min_value=1, max_value=255),))


def _list(title, help_text, minimum=0, maximum=100):
    return List(title=Title(title), element_template=_string("Value", help_text),
                custom_validate=(LengthInRange(min_value=minimum, max_value=maximum),))


def _number(title, default, minimum, maximum, help_text):
    return Integer(title=Title(title), prefill=DefaultValue(default), help_text=Help(help_text),
                   custom_validate=(NumberInRange(min_value=minimum, max_value=maximum),))


def _zone():
    return Dictionary(elements={
        "zone": DictElement(required=True, parameter_form=_string("DNS zone", "Absolute forward or reverse DNS zone.")),
        "sources": DictElement(required=True, parameter_form=_list("Authoritative sources",
            "First source is primary. Use axfr:192.0.2.53 or file:export-id for private zone exports.", 1, 8)),
        "key": DictElement(parameter_form=_string("TSIG key file ID", "Optional private site key file ID, not the secret itself.")),
        "protected": DictElement(parameter_form=_list("Protected owner patterns", "Shell-style glob on absolute lower-case names. Changes are CRIT.")),
        "muted": DictElement(parameter_form=_list("Muted owner patterns", "Changes remain in history but do not alert; protection wins.")),
        "muted_types": DictElement(parameter_form=_list("Muted RR types", "Uppercase DNS types; protection wins. Serial-only SOA changes are muted.")),
        "replication_grace": DictElement(parameter_form=_number("Replication grace (seconds)", 300, 0, 86400, "WARN during grace, CRIT afterwards.")),
        "export_max_age": DictElement(parameter_form=_number("Maximum export age (seconds)", 900, 1, 86400, "Reject stale and future-dated zone files.")),
        "resolution_limit": DictElement(parameter_form=_number("Maximum active queries per zone", 0, 0, 1000, "Zero disables active checks. An incomplete bounded check is UNKNOWN.")),
    })


def _form():
    return Dictionary(elements={"zones": DictElement(required=True, parameter_form=List(
        title=Title("DNS zones"), element_template=_zone(), custom_validate=(LengthInRange(min_value=1, max_value=16),)))},
        help_text=Help("Runs read-only authoritative DNS collection from the monitoring site. Restrict rule editing to trusted administrators."))


rule_spec_dns_zone_monitor = SpecialAgent(name="dns_zone_monitor", title=Title("DNS Zone Monitor"),
    topic=Topic.NETWORKING, parameter_form=_form)
