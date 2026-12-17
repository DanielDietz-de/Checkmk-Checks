#!/usr/bin/env python3
"""Setup rule for the Synology Active Backup for Microsoft 365 special agent."""

from cmk.rulesets.v1 import Help, Title
from cmk.rulesets.v1.form_specs import BooleanChoice, DefaultValue, DictElement, Dictionary, Password, String, migrate_to_password
from cmk.rulesets.v1.rule_specs import SpecialAgent, Topic


def _parameter_form() -> Dictionary:
    return Dictionary(
        title=Title("Synology Active Backup for Microsoft 365"),
        help_text=Help(
            "Retrieves the token-protected JSON status endpoint exposed by the Synology "
            "Active Backup collector over verified HTTPS. Use a DNS name in the certificate."
        ),
        elements={
            "api_host": DictElement(
                required=True,
                parameter_form=String(
                    title=Title("Collector host name or IP address"),
                    help_text=Help("Synology NAS address reachable from the Checkmk site."),
                ),
            ),
            "api_port": DictElement(
                required=True,
                parameter_form=String(
                    title=Title("Collector API port"),
                    help_text=Help("HTTPS defaults to 443. Set the actual proxy or tunnel port."),
                    prefill=DefaultValue("443"),
                ),
            ),
            "ca_file": DictElement(
                parameter_form=String(title=Title("Additional trusted CA bundle (absolute PEM path)")),
            ),
            "protected_http": DictElement(
                parameter_form=BooleanChoice(
                    title=Title("Allow HTTP only inside a separately encrypted tunnel"),
                    prefill=DefaultValue(False),
                ),
            ),
            "api_token": DictElement(
                required=True,
                parameter_form=Password(
                    title=Title("Collector API token"),
                    help_text=Help(
                        "Use the Checkmk Password Store. Checkmk passes only a secret reference "
                        "to the special agent on Checkmk 2.5."
                    ),
                    migrate=migrate_to_password,
                ),
            ),
            "timeout": DictElement(
                required=True,
                parameter_form=String(
                    title=Title("Request timeout in seconds"),
                    prefill=DefaultValue("10"),
                ),
            ),
        },
    )


rule_spec_synology_active_backup_m365 = SpecialAgent(
    topic=Topic.GENERAL,
    name="synology_active_backup_m365",
    title=Title("Synology Active Backup for Microsoft 365"),
    parameter_form=_parameter_form,
)
