"""Construct the bounded DNS zone collector invocation without embedding secrets."""

import json
from cmk.server_side_calls.v1 import HostConfig, SpecialAgentCommand, SpecialAgentConfig, noop_parser


def commands(params, host_config: HostConfig):
    """Pass operator rules as JSON; TSIG material stays in private site files."""
    yield SpecialAgentCommand(command_arguments=["--host", str(host_config.name), "--config",
                                                 json.dumps(params, ensure_ascii=True)])


special_agent_dns_zone_monitor = SpecialAgentConfig(
    name="dns_zone_monitor", parameter_parser=noop_parser, commands_function=commands,
)
