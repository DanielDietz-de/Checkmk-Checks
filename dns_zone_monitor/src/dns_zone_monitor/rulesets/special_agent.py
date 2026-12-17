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
                    "Initial discovery stages a candidate; review and explicitly approve it before relying on content checks. "
                    "Zone mode retains the original complete-collection workflow."
                ),
            ),
        ),
        "transport_policy": DictElement(parameter_form=SingleChoice(
            title=Title("DNS transport policy"),
            elements=[
                SingleChoiceElement(name="strict", title=Title("Dual Stack - Strict")),
                SingleChoiceElement(name="ipv4", title=Title("IPv4 only - Monitor all DNS records")),
                SingleChoiceElement(name="ipv6", title=Title("IPv6 only - Monitor all DNS records")),
                SingleChoiceElement(name="best_effort", title=Title("Dual Stack - Best effort")),
            ],
            prefill=DefaultValue("strict"),
            help_text=Help("External mode. Select DNS destinations only. A and AAAA records remain monitored. "
                           "Best effort requires a fully responding opposite-family address of the same public NS."),
        )),
        "transfer_policy": DictElement(parameter_form=SingleChoice(
            title=Title("Zone transfer policy"),
            elements=[
                SingleChoiceElement(name="legacy", title=Title("Default - Warn on unavailable transfers")),
                SingleChoiceElement(name="required", title=Title("Required")),
                SingleChoiceElement(name="optional", title=Title("Optional")),
                SingleChoiceElement(name="disabled", title=Title("Disabled")),
            ],
            prefill=DefaultValue("legacy"),
            help_text=Help("External mode. Required demands successful transfers. Optional treats unavailable "
                           "transfers as information. Disabled skips AXFR. File checks and coverage remain active."),
        )),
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
        "initial_discovery": DictElement(parameter_form=BooleanChoice(
            title=Title("Automatically discover the initial reference"),
            prefill=DefaultValue(True),
            help_text=Help("Stage a complete consistent transfer when available, otherwise a partial candidate from direct authoritative queries. Never approve automatically."),
        )),
        "discovery_names": DictElement(parameter_form=_list(
            "Additional names for record discovery",
            "Relative names or absolute in-zone DNS names. Add uncommon hosts and reverse PTR owners; discovery never queries names outside this zone.", 128,
        )),
        "discovery_types": DictElement(parameter_form=_list(
            "Additional RR types for record discovery",
            "Add record types beyond common A, AAAA, MX, TXT, CNAME, NS, SOA, SRV, CAA, DNSKEY, DS, HTTPS and PTR. No ANY or transfer pseudo-types.", 32,
        )),
        "dkim_selectors": DictElement(parameter_form=_list(
            "Additional DKIM selectors", "Selectors under _domainkey. Common selectors are checked automatically.", 32,
        )),
        "discovery_nsec": DictElement(parameter_form=BooleanChoice(
            title=Title("Use classical NSEC links as discovery hints"),
            prefill=DefaultValue(True),
            help_text=Help("Bounded traversal; records are independently queried. A closed NSEC cycle is not a completeness or DNSSEC authenticity proof."),
        )),
        "discovery_ct": DictElement(parameter_form=BooleanChoice(
            title=Title("Opt in to public Certificate Transparency name hints (crt.sh)"),
            prefill=DefaultValue(False),
            help_text=Help("Sends the public zone name to crt.sh over HTTPS. Optional, never required for monitoring. Do not enable for private DNS zones."),
        )),
        "discovery_budget": DictElement(parameter_form=_number(
            "Initial discovery time budget (seconds)", 45, 5, 120,
            "Separate bounded budget for candidate creation; does not consume ongoing direct-query or AXFR budgets.",
        )),
        "discovery_limit": DictElement(parameter_form=_number(
            "Maximum discovery DNS queries per zone", 4000, 100, 12000,
            "Counts authoritative queries across endpoints. Results remain partial when enumeration is unavailable.",
        )),
        "discovery_request": DictElement(parameter_form=_string(
            "Stage or refresh candidate (unique request ID)",
            "Use a new request ID to stage another frozen candidate, e.g. a change ticket. Leave the existing approved baseline active. For a trusted private export, also set the reference file ID below.",
        )),
        "reference_file": DictElement(parameter_form=_string(
            "Trusted reference file ID (optional)", "Private site imports/<ID>.zone; used only with a new staging request. No live-export freshness requirement.",
        )),
        "baseline_approval": DictElement(parameter_form=_string(
            "Approve reviewed baseline (one-time code)",
            "Copy the exact Setup approval code shown by the Baseline service after reviewing the frozen candidate in HW/SW inventory. Save and activate changes. A used or stale code cannot approve a different candidate.",
        )),
        "allow_partial_baseline": DictElement(parameter_form=BooleanChoice(
            title=Title("Explicitly accept PARTIAL reference coverage"),
            prefill=DefaultValue(False),
            help_text=Help("Required only to approve a partial candidate with its exact one-time code. Cannot downgrade an already approved complete reference."),
        )),
        "delegation_approval": DictElement(parameter_form=_string(
            "Approve reviewed delegation (one-time code)",
            "Copy the code from the Delegation service after reviewing parent NS, DS, glue and addresses. A separate exact approval; save and activate changes.",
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
