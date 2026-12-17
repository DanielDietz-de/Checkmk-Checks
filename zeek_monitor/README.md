# Zeek standalone and cluster monitoring

<!-- compatibility-badges:start -->
![Checkmk min](https://img.shields.io/badge/Checkmk%20min-2.4.0p34-2f4f4f) ![packaged](https://img.shields.io/badge/packaged-2.5.0p9-blue) ![usable until](https://img.shields.io/badge/usable%20until-2.5.99-green)
<!-- compatibility-badges:end -->

Monitor a standalone Zeek sensor or a cluster logger with six native Checkmk checks. Install on the host that owns the current logs. Use the same package for any traffic mix. No DNS, particular zone, Windows domain, controller, database, external exporter or other MKP is required.

The agent reads local data once per collection interval. The site validates counters, evaluates thresholds and discovers services from the returned inventory. No network connections, shell commands, traffic injection, policy changes or persistent state are needed on the agent. Notifications follow the site's existing rules.

## Installation

The initial 1.0.0 targets Checkmk 2.4.0p34 and 2.5.0p9. Use Python 3.11 or newer on the monitored host. The plug-in uses only the standard library. Install as the Checkmk site user from the extracted, verified release directory.

```sh
sha256sum -c zeek_monitor-1.0.0.mkp.sha256
mkp add zeek_monitor-1.0.0.mkp
mkp enable zeek_monitor 1.0.0
cmk-validate-plugins
mkp list
```

### Agent Bakery

In Setup, search for **Zeek standalone and cluster collector (Linux)** under agent rules. Match only hosts with this role using folders, labels or explicit host conditions. Enable deployment and set an asynchronous interval of 10–60 seconds (default 30). Bake and sign the agent, roll it out through your existing agent update policy and check the installed version on one pilot host. A change to collection fields requires a new bake. Disabling the matching rule omits the files from the next build.

There is no password or API key in this rule.

### Manual agent installation

For sites without Agent Bakery, copy the following **from the site** under ~/local/share/check_mk/agents to the monitored Linux host.

| Site file | Destination on monitored host | Mode |
| --- | --- | --- |
| plugins/mk_zeek_monitor | /usr/lib/check_mk_agent/plugins/30/mk_zeek_monitor | 0755 |
| config/zeek_monitor.json | /etc/check_mk/zeek_monitor.json | 0644 or 0600 |

Use trusted root-owned directories and files. Only root or the agent account may own settings. Group or world write access, symbolic links on the final component and settings above 8192 bytes are rejected. Keep examples off active hosts until edited. Protect the agent transport with TLS. Output contains measurements and item identifiers. Do not put secrets or personal data in identifiers.

## Configuration

### Zeek prerequisites

Use the [Zeek statistics policy](https://docs.zeek.org/en/lts/scripts/policy/misc/stats.zeek.html). Enable the other two policies only when needed. The following lines belong in the site policy under the control of the Zeek administrator. The collector does not install or reload them.

```zeek
@load policy/misc/stats
# Optional for process metrics
@load policy/frameworks/telemetry/log
# Optional for TCP acknowledgment analysis
@load policy/misc/capture-loss
```

Tested input is Zeek 9.0.2 with JSON Lines or native ASCII with tab separation, standard unset markers and a #fields header. Preserve ts, peer and the standard field names. Check time synchronization, interval and log rotation. Use one collector per complete log view. With sharded or multiple independent loggers, match the expected inventory to each view. The collector never joins independent directories or guesses a peer's role from its name.

The baseline configuration in the MKP is suitable for first discovery. Change the directory as needed. This example requires five specific processes including two capture workers. Use real peer identifiers from your own statistics. Empty lists allow discovery without a baseline.

```json
{
  "directory": "/opt/zeek/logs/current",
  "expected_peers": [
    "logger-1",
    "manager",
    "proxy-1"
  ],
  "expected_captures": [
    "worker-1",
    "worker-2"
  ],
  "minimum_captures": 2,
  "discover_logs": true,
  "required_logs": [],
  "telemetry": true,
  "capture_loss": true
}
```

| Bakery field | Default and use |
| --- | --- |
| Current log directory | /opt/zeek/logs/current on the agent. Use a protected absolute path. A parent or current directory link used for rotation is supported. |
| Expected peers | Empty. Pin stable control peers or the standalone peer here to detect absence on the first scan. |
| Expected capture peers | Empty. Each entry also requires a peer heartbeat. Use for exact worker identities or a live standalone sensor. |
| Minimum current capture sources | 0 permits offline analyses. Set 1 for a live standalone deployment or a required worker count for elastic clusters. |
| Discover log streams | Enabled. Log stems are sent as service items. Disable and use the explicit list for sensitive or highly dynamic stream names. |
| Required active log streams | Empty. List only continuously written streams by stem, such as conn. An idle protocol can be entirely normal. A log modification time is a write signal, never proof of a particular event. |
| Collect process telemetry | Disabled. Requires the [telemetry policy](https://docs.zeek.org/en/lts/frameworks/telemetry.html) and the standard process CPU, start time, RSS and file descriptor series. |
| Evaluate TCP loss estimates | Disabled. Requires the [capture loss policy](https://docs.zeek.org/en/lts/scripts/policy/misc/capture-loss.zeek.html) and TCP acknowledgments. Leave off on UDP-only networks. |

Identifiers use up to 96 ASCII letters, digits, underscores, dots, colons or hyphens, beginning with a letter, digit or underscore. Each list accepts up to 256 distinct identifiers subject to the 8 KiB configuration limit. A complete log view supports up to 256 reporting peers per source. Set thresholds above actual emission, agent collection and poll delays. For example, for a 60-second stats interval a 180-second heartbeat limit can provide earlier failure detection than the default for 5-minute intervals.

### Discovery and service parameters

```sh
# Monitored host
/usr/lib/check_mk_agent/plugins/30/mk_zeek_monitor
# Site user
cmk -d HOST | grep -A1 '^<<<zeek_monitor:'
cmk -I HOST
cmk -nv HOST
cmk -M zeek_monitor_inventory
```

In Setup assign **Periodic service discovery** and **Automatically update service configuration** to the intended hosts. Add new services and keep vanished services for review. Review the first discovery and activate changes. Monitor missing agent sections via Checkmk. Automatic discovery never edits the required inventory. A newly installed host cannot detect an unseen worker by name until you add an expected identity. Pin important peers and set the minimum independently.

| Service | Measurement and alert behavior |
| --- | --- |
| Zeek inventory | All reporting peers and the configured capture minimum. A missing or stale expected peer is CRIT. Invalid sources are UNKNOWN. |
| Zeek peer ITEM | Interval packet and event counts, memory and active TCP, UDP and ICMP connections. Stale or missing reports are CRIT. |
| Zeek capture ITEM | Interval drop percentage and optional packet lag. An idle interval has no percentage. Missing counters do not imply zero loss. |
| Zeek process ITEM | Optional CPU percentage per core, resident bytes and open file descriptors. New processes need two samples for a CPU rate. |
| Zeek TCP loss ITEM | Optional estimate based on TCP acknowledgments and gaps. Too few acknowledgments give UNKNOWN. This does not measure UDP loss. |
| Zeek log ITEM | Size and modification age by log stem. Only explicitly required streams alert on age or absence. Protocol payloads are never read. |

Inventory counts fresh reports. It does not roll up every child alert. A high drop rate or CPU utilization is reported by the affected service. A healthy heartbeat alone cannot confirm a mirror port, connectivity between peers or policy enforcement. The agent observes logged activity and does not query ZeekControl. Monitor service units and hosts separately. For client-specific DNS evidence use [zeek_dns](../zeek_dns) with its optional statistics path omitted.

Statistics are per interval. Drop percentage uses dropped divided by processed plus dropped. A peer with only a heartbeat (for example a proxy) has no live capture service unless explicitly required. A missing drop counter on a required capture is UNKNOWN. CPU is the change in combined user and system CPU time divided by elapsed sample time, expressed as percent of one core. Values can exceed 100. A restart or one sample yields UNKNOWN for the rate. The TCP estimate uses gaps and ACKs independently of local capture drops. It cannot establish how many UDP packets were missed.

Search for **Zeek standalone and cluster thresholds** in Setup. Host parameters apply without an agent rebuild. Alert levels use strict greater-than comparisons. Warning must be below critical. One percent equals 100 basis points.

| Setting | Default | Range |
| --- | ---: | --- |
| Maximum age of the agent snapshot in seconds | 180 | 30–86400 |
| Maximum age of a peer or capture in seconds | 660 | 5–86400 |
| Maximum age of process telemetry in seconds | 180 | 5–86400 |
| Maximum age of the TCP loss estimate in seconds | 2100 | 5–86400 |
| Minimum number of TCP acknowledgments for a loss estimate | 10 | 1–10000000 |
| Warning drop rate in basis points | 10 | 0–10000 |
| Critical drop rate in basis points | 100 | 1–10000 |
| Warning packet lag in milliseconds | 1000 | 0–86400000 |
| Critical packet lag in milliseconds | 5000 | 1–86400000 |
| Warning estimated TCP loss in basis points | 100 | 0–10000 |
| Critical estimated TCP loss in basis points | 500 | 1–10000 |
| Warning process CPU in percent of one core | 85 | 0–100000 |
| Critical process CPU in percent of one core | 98 | 1–100000 |
| Warning required log age in seconds | 600 | 0–604800 |
| Critical required log age in seconds | 1800 | 1–604800 |

## Failure handling, migration and removal

A stale agent snapshot, missing statistics source, forbidden file, invalid payload or inconsistent rule produces UNKNOWN. An absent expected peer, expired heartbeat or insufficient live capture count is CRIT. A previously observed peer absent from a successful inventory remains critical until reviewed. A missing optional log stream is inactive. Required logs must be present, nonempty and recent. Disable optional sources deliberately and retire their old services after the next discovery.

The agent pins one current directory per invocation. It reads up to 4 MiB each of stats.log and capture_loss.log and 16 MiB of telemetry.log, up to 64 KiB per record. It skips unfinished trailing records. It examines at most 4096 directory entries and 512 log streams. Only metadata is read for protocol streams. Optional source failures are isolated. A whole-sample deadline of 6 seconds and a 512 KiB response limit apply. There is no agent-side retry beyond normal Checkmk polling. When a file rotates or the tail is too small to contain a full reporting cycle, review timestamps, source sizes and peer names. A first incomplete telemetry cycle may need a second sample. Never post raw security logs in issues.

For migration, first discover these services and compare actual coverage. If also using **Zeek DNS sensor health**, omit its standalone statistics setting, rebake and retire only the old packet service. Keep any intended DNS proof services. All packages are independent. This first version has no previous rules or credentials to convert.

To roll back, restore the previous agent configuration and service selection. Disable deployment and rebake, or remove the two manual agent files above. Review vanished services, Setup rules and access grants. As the site user run `mkp disable zeek_monitor 1.0.0` and `mkp remove zeek_monitor 1.0.0`. Remove any optional Zeek policy only if its owner confirms there are no other consumers.

## Validation

Run `python3 -m pytest -q zeek_monitor/tests` at the repository root. With the MKP installed in an isolated site run `python3 zeek_monitor/tests/test_zeek_monitor.py --installed` as site user. This tests real registration, Bakery artifacts, Setup forms, discovery and checks. The open editions cannot sign or build commercial agent installers.

For acceptance compare discovered peers with the intended topology, verify that worker metrics remain separate and detect a missing required worker using a disposable test source. Restore the worker and confirm recovery without rediscovery. Validate site-specific permissions, real traffic volume, clock skew and rotation before enabling notifications.

<!-- code-derived-reference:start -->
## Code-derived operational reference

This section is generated from the canonical manifest and current source tree. Edit the code or manifest first, then run `python3 tools/ci/generate_package_reference.py --write` from the repository root.

### Installation

- Canonical package: `zeek_monitor` version `1.0.0`; minimum Checkmk version `2.4.0p34`; maximum asserted version: 2.5.99.
- Canonical manifest: `zeek_monitor/src/info`; it declares 11 packaged files.
- No committed MKP artifact is present; build and validate the package from `src/` before installation.
- No committed checksum file is present; do not distribute an unverified locally built artifact.
- Source under `src/` is authoritative; generated MKP files and this reference must match it.

### Configuration and components

- **Agent-based checks:** `src/zeek_monitor/agent_based/zeek_monitor.py`.
- **Rulesets:** `src/zeek_monitor/rulesets/zeek_monitor.py`.
- **Bakery:** `src/lib/python3/cmk/base/cee/plugins/bakery/zeek_monitor.py`.
- **Check manuals:** `src/zeek_monitor/checkman/zeek_monitor_capture`, `src/zeek_monitor/checkman/zeek_monitor_inventory`, `src/zeek_monitor/checkman/zeek_monitor_log`, `src/zeek_monitor/checkman/zeek_monitor_loss`, `src/zeek_monitor/checkman/zeek_monitor_peer`, `src/zeek_monitor/checkman/zeek_monitor_process`.
- **Other packaged source:** `src/agents/config/zeek_monitor.json`, `src/agents/plugins/mk_zeek_monitor`.
- Registered check plug-in names: `zeek_monitor_capture`, `zeek_monitor_inventory`, `zeek_monitor_log`, `zeek_monitor_loss`, `zeek_monitor_peer`, `zeek_monitor_process`.

### Validation

- Package-specific tests: `tests/test_zeek_monitor.py`.
- Any behavior change must update or add focused tests before the generated documentation is refreshed.

### Security

- No Checkmk password or secret form was detected in the current package source.
- Static analysis did not identify a supported direct remote-network client. This is not proof of network isolation; review extensionless and non-Python executables before deployment.

### Troubleshooting

- Emitted Checkmk sections detected in source: `zeek_monitor`.
- Verify deployment path, permissions, registration name, and the exact input/output contract represented by the source files above.
<!-- code-derived-reference:end -->
