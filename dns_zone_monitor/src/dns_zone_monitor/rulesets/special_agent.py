"""Configure independent external-DNS checks with supported Checkmk Setup APIs.

Rules contain public DNS targets and monitoring policy only. The site keeps the
approved reference and optional TSIG key in private files. External monitoring
is the default; complete zone collection is an optional additional input.
"""

from cmk.rulesets.v1 import Help, Title
from cmk.rulesets.v1.form_specs import (
    BooleanChoice,
    DefaultValue,
    DictElement,
    Dictionary,
    Float,
    Integer,
    List,
    SingleChoice,
    SingleChoiceElement,
    String,
)
from cmk.rulesets.v1.form_specs.validators import LengthInRange, NumberInRange
from cmk.rulesets.v1.rule_specs import SpecialAgent, Topic


def _string(title: str, help_text: str) -> String:
    return String(
        title=Title(title),
        help_text=Help(help_text),
        custom_validate=(LengthInRange(min_value=1, max_value=255),),
    )


def _list(title: str, help_text: str, maximum: int = 100) -> List:
    return List(
        title=Title(title),
        element_template=_string("Value", help_text),
        custom_validate=(LengthInRange(min_value=0, max_value=maximum),),
    )


def _number(title: str, default: int, minimum: int, maximum: int, help_text: str) -> Integer:
    return Integer(
        title=Title(title),
        prefill=DefaultValue(default),
        help_text=Help(help_text),
        custom_validate=(NumberInRange(min_value=minimum, max_value=maximum),),
    )


def _zone() -> Dictionary:
    """Expose independent query and collection settings without an API prerequisite."""
    return Dictionary(elements={
        "zone": DictElement(
            required=True,
            parameter_form=_string("DNS zone", "Forward or reverse DNS zone, for example example.org."),
        ),
        "mode": DictElement(
            required=True,
            parameter_form=SingleChoice(
                title=Title("Monitoring mode"),
                elements=[
                    SingleChoiceElement(name="external", title=Title("External DNS: verify approved baseline independently")),
                    SingleChoiceElement(name="zone", title=Title("Complete zone collection (AXFR or zone-file import)")),
                ],
                prefill=DefaultValue("external"),
                help_text=Help(
                    "External mode keeps querying authoritative DNS servers when AXFR or imports fail. "
                    "Import and explicitly approve a trusted baseline before relying on content checks. "
                    "Zone mode retains the original complete-collection workflow."
                ),
            ),
        ),
        "discover_authorities": DictElement(
            parameter_form=BooleanChoice(
                title=Title("Discover public authoritative servers and delegation"),
                prefill=DefaultValue(True),
                help_text=Help(
                    "Follow the public DNS hierarchy independently of the provider API. "
                    "Monitor parent NS, DS and glue against a separately approved delegation reference. "
                    "Disable for private DNS zones and configure query servers explicitly."
                ),
            ),
        ),
        "query_servers": DictElement(parameter_form=_list(
            "Pinned authoritative server IP addresses",
            "Optional IPv4/IPv6 addresses, independent of AXFR. Existing approved targets remain monitored "
            "when the public delegation changes. No provider API or recursive resolver is required.",
            16,
        )),
        "sources": DictElement(parameter_form=_list(
            "Optional complete zone sources",
            "Use axfr:192.0.2.53 or file:export-id. All sources must expose the same DNS view. "
            "A failed source does not disable direct baseline verification in external mode.",
            8,
        )),
        "key": DictElement(parameter_form=_string(
            "TSIG key file ID", "Optional private site key file ID for AXFR; never enter the secret itself.",
        )),
        "change_state": DictElement(parameter_form=SingleChoice(
            title=Title("State for detected DNS content changes"),
            elements=[
                SingleChoiceElement(name="warning", title=Title("WARN")),
                SingleChoiceElement(name="critical", title=Title("CRIT")),
            ],
            prefill=DefaultValue("critical"),
            help_text=Help("External DNS security monitoring defaults to CRIT. Protected owners always use CRIT."),
        )),
        "protected": DictElement(parameter_form=_list(
            "Protected owner patterns",
            "Shell-style glob on absolute lower-case names. Changes are CRIT and protection takes precedence over muting.",
        )),
        "muted": DictElement(parameter_form=_list(
            "Muted owner patterns",
            "Keep changes in history without alerting for these owner patterns. Protection takes precedence.",
        )),
        "muted_types": DictElement(parameter_form=_list(
            "Muted RR types",
            "Uppercase DNS types. Protection takes precedence. Serial-only SOA changes are muted by default.",
        )),
        "replication_grace": DictElement(parameter_form=_number(
            "Replication grace (seconds)", 300, 0, 86400,
            "Report inconsistent source content as WARN during grace, then CRIT.",
        )),
        "export_max_age": DictElement(parameter_form=_number(
            "Maximum export age (seconds)", 900, 1, 86400,
            "Reject stale and future-dated live zone-file exports. An explicitly approved reference is persistent.",
        )),
        "resolution_limit": DictElement(parameter_form=_number(
            "Maximum authoritative queries per zone", 20000, 1, 200000,
            "Budget across all known RRsets and servers. Incomplete coverage is reported explicitly; "
            "external baseline verification cannot be disabled by setting this limit to zero.",
        )),
        "query_timeout": DictElement(parameter_form=Float(
            title=Title("Timeout per DNS query"),
            unit_symbol="s",
            prefill=DefaultValue(2.0),
            help_text=Help("Timeout for each direct DNS query, between 0.2 and 10 seconds."),
            custom_validate=(NumberInRange(min_value=0.2, max_value=10.0),),
        )),
        "query_budget": DictElement(parameter_form=_number(
            "Direct-query time budget per zone (seconds)", 45, 5, 300,
            "Independent of full-zone collection. Configure the Checkmk datasource timeout to cover all selected zones.",
        )),
        "collect_budget": DictElement(parameter_form=_number(
            "Full-zone collection time budget per zone (seconds)", 8, 1, 60,
            "Bound optional AXFR/import work separately so it cannot consume the direct-query budget.",
        )),
    })


def _form() -> Dictionary:
    return Dictionary(
        elements={"zones": DictElement(
            required=True,
            parameter_form=List(
                title=Title("DNS zones"),
                element_template=_zone(),
                custom_validate=(LengthInRange(min_value=1, max_value=16),),
            ),
        )},
        help_text=Help(
            "Provider-independent DNS integrity monitoring from the Checkmk site. "
            "Only a full current AXFR can establish public whole-zone enumeration; "
            "queries against the approved reference verify known RRsets and cannot exclude unknown names. "
            "Restrict rule editing to trusted administrators."
        ),
    )


rule_spec_dns_zone_monitor = SpecialAgent(
    name="dns_zone_monitor",
    title=Title("DNS Zone Monitor"),
    topic=Topic.NETWORKING,
    parameter_form=_form,
)
