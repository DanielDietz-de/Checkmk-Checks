# Zeek DNS sensor health

<!-- compatibility-badges:start -->
![Checkmk min](https://img.shields.io/badge/Checkmk%20min-2.4.0p34-2f4f4f) ![packaged](https://img.shields.io/badge/packaged-2.5.0p9-blue) ![usable until](https://img.shields.io/badge/usable%20until-2.5.99-green)
<!-- compatibility-badges:end -->

Monitor standalone Zeek packet drops and verify a positive DNS canary on the intended client to resolver path. This is an independent Linux agent extension. No other custom MKP is required.

## Installation

The initial 1.0.0 targets Checkmk 2.4.0p34 and 2.5.0p9. Use Python 3.11 or newer on the monitored host. The plug-in uses only the standard library. Install as the Checkmk site user from the extracted, verified release directory.

```sh
sha256sum -c zeek_dns-1.0.0.mkp.sha256
mkp add zeek_dns-1.0.0.mkp
mkp enable zeek_dns 1.0.0
cmk-validate-plugins
mkp list
```

### Agent Bakery

In Setup, search for **Zeek DNS sensor health collector (Linux)** under agent rules. Match only hosts with this role using folders, labels or explicit host conditions. Enable deployment and set an asynchronous interval of 10–60 seconds (default 30). Bake and sign the agent, roll it out through your existing agent update policy and check the installed version on one pilot host. A change to collection fields requires a new bake. Disabling the matching rule omits the files from the next build.

There is no password or API key in this rule.

### Manual agent installation

For sites without Agent Bakery, copy the following **from the site** under ~/local/share/check_mk/agents to the monitored Linux host.

| Site file | Destination on monitored host | Mode |
| --- | --- | --- |
| plugins/mk_zeek_dns | /usr/lib/check_mk_agent/plugins/30/mk_zeek_dns | 0755 |
| config/zeek_dns.json | /etc/check_mk/zeek_dns.json | 0644 or 0600 |

Use trusted root-owned directories and files. Only root or the agent account may own settings. Group or world write access, symbolic links on the final component and settings above 8192 bytes are rejected. Keep examples off active hosts until edited. Protect the agent transport with TLS. Output contains measurements and item identifiers. Do not put secrets or personal data in identifiers.

## Configuration

Select the current Zeek **DNS log** in JSON Lines. Use a trusted directory. Rotation via a parent directory link is supported. A final symlink is rejected. The DNS proof works independently on a standalone sensor or on a logger with the intended DNS traffic.

The **Statistics log** field is optional. Omit the stats key for DNS proof only, especially on clusters and when using [zeek_monitor](../zeek_monitor). Existing configurations with the key still discover the original packet service. It expects one standalone JSON stream with ts, pkts_proc and pkts_dropped. Detecting different peers in the tail returns UNKNOWN. A bounded tail cannot certify a single-peer topology. Use zeek_monitor for per-peer data. After migrating, explicitly retire the old DNS Zeek packets service.

**Observed client paths** accepts 1–64 unique profiles. Each defines a stable name, the original client IPv4, observed DNS server IPv4, controlled zone and expected IPv4 answer. The DNS content collector on the designated client can generate the marker. Only a matching proof-TOKEN.ok.ZONE A query on UDP or TCP port 53 with NOERROR and the sole expected address counts. Mirror both directions before the Windows DNS cache. The monitored client and resolver must be different.

Drops are per interval. A basis point is 0.01 percent. This check cannot prove the SPAN port delivered every packet. It reads at most 256,000 bytes of statistics and 16,000,000 bytes of the current DNS log, with 64 KiB per line. If the marker rotates out or is displaced, investigate the log window and probe frequency. This service does not classify tunnels or inspect encrypted DNS. See [Zeek statistics](https://docs.zeek.org/en/lts/scripts/policy/misc/stats.zeek.html).

Example of the nonsecret host configuration:

```json
{
  "dns": "/opt/zeek/logs/current/dns.log",
  "stats": "/opt/zeek/logs/current/stats.log",
  "paths": [
    {
      "name": "primary",
      "server": "192.168.56.11",
      "zone": "canary.example.test",
      "answer": "192.0.2.10",
      "client": "192.168.56.31"
    }
  ]
}
```

### Discovery and service parameters

Run the collector on the monitored host and look for the section `<<<zeek_dns:sep(0)>>>`. Then check the raw agent output from the site and discover the new services. Replace HOST with the monitored host name.

```sh
# Monitored host
/usr/lib/check_mk_agent/plugins/30/mk_zeek_dns
# Checkmk site
cmk -d HOST | grep -A1 '^<<<zeek_dns:'
cmk -I HOST
cmk -nv HOST
```

In Setup use **Periodic service discovery** and **Automatically update service configuration** for these hosts. Add new services and keep vanished services for review. Review the first discovery and activate changes. A previously monitored item absent from a successful inventory goes CRIT. An absent section must also be covered by the Checkmk service for missing agent data. Do not automatically delete a security control on disappearance. A role rule must be assigned before first deployment. No network scans or global changes are performed.

| Service | State and measurements |
| --- | --- |
| DNS Zeek packets (optional) | Drops divided by processed plus dropped packets above 0.1 percent are WARN and above 1 percent CRIT. A zero interval or unavailable drop counter is UNKNOWN. |
| DNS Zeek proof ITEM | The last matching proof older than 90 seconds is WARN and older than 180 seconds CRIT. No correct proof in the bounded current log is CRIT. Only the exact configured source, resolver, query pattern, type, port and answer count. |

Search Setup for **Zeek DNS sensor health thresholds** to override host-level limits without rebaking. The state descriptions use defaults. Warning must be lower than critical. Alerts use strict greater-than comparisons.

| Setting | Default | Range |
| --- | ---: | --- |
| Maximum sample age in seconds | 180 | 30–86400 |
| Warning drop rate in basis points | 10 | 0–10000 |
| Critical drop rate in basis points | 100 | 0–10000 |
| Warning canary age in seconds | 90 | 1–86400 |
| Critical canary age in seconds | 180 | 1–86400 |

## Failure handling, migration and removal

A malformed, missing or stale observation produces UNKNOWN. Compare host clocks, sample age, permissions and the actual source first. A deadline of 6 seconds bounds collection. Errors do not expose raw data. Disable any former local check for the same service before discovery. This first native package has no saved-rule migration. Keep the prior configuration and archives for rollback.

To remove, disable deployment and rebake, or remove only these agent files on manually managed hosts. Retire associated credentials through their owner. Review vanished services and remove the host rules. As site user, run `mkp disable zeek_dns 1.0.0` and `mkp remove zeek_dns 1.0.0`. Reinstall the previous package and settings if rolling back.

## Validation

Run `python3 -m pytest -q zeek_dns/tests` at the repository root. In a clean test site with the MKP installed run `python3 zeek_dns/tests/test_zeek_dns.py --installed` as site user. The latter uses actual Checkmk registration, rule forms, Bakery files, parsers, discovery, failure paths and metrics. The open editions validate the Bakery API, not commercial installer generation. A site-specific signed-agent rollout and the real data sources require separate acceptance.

<!-- code-derived-reference:start -->
## Code-derived operational reference

This section is generated from the canonical manifest and current source tree. Edit the code or manifest first, then run `python3 tools/ci/generate_package_reference.py --write` from the repository root.

### Installation

- Canonical package: `zeek_dns` version `1.0.0`; minimum Checkmk version `2.4.0p34`; maximum asserted version: 2.5.99.
- Canonical manifest: `zeek_dns/src/info`; it declares 7 packaged files.
- No committed MKP artifact is present; build and validate the package from `src/` before installation.
- No committed checksum file is present; do not distribute an unverified locally built artifact.
- Source under `src/` is authoritative; generated MKP files and this reference must match it.

### Configuration and components

- **Agent-based checks:** `src/zeek_dns/agent_based/zeek_dns.py`.
- **Rulesets:** `src/zeek_dns/rulesets/zeek_dns.py`.
- **Bakery:** `src/lib/python3/cmk/base/cee/plugins/bakery/zeek_dns.py`.
- **Check manuals:** `src/zeek_dns/checkman/zeek_dns_packets`, `src/zeek_dns/checkman/zeek_dns_proof`.
- **Other packaged source:** `src/agents/config/zeek_dns.json`, `src/agents/plugins/mk_zeek_dns`.
- Registered check plug-in names: `zeek_dns_packets`, `zeek_dns_proof`.

### Validation

- Package-specific tests: `tests/test_zeek_dns.py`.
- Any behavior change must update or add focused tests before the generated documentation is refreshed.

### Security

- No Checkmk password or secret form was detected in the current package source.
- Static analysis did not identify a supported direct remote-network client. This is not proof of network isolation; review extensionless and non-Python executables before deployment.

### Troubleshooting

- Emitted Checkmk sections detected in source: `zeek_dns`.
- Verify deployment path, permissions, registration name, and the exact input/output contract represented by the source files above.
<!-- code-derived-reference:end -->
