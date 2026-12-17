# DNS policy writer and enforcement

<!-- compatibility-badges:start -->
![Checkmk min](https://img.shields.io/badge/Checkmk%20min-2.4.0p34-2f4f4f) ![packaged](https://img.shields.io/badge/packaged-2.5.0p9-blue) ![usable until](https://img.shields.io/badge/usable%20until-2.5.99-green)
<!-- compatibility-badges:end -->

Read an independent DNS policy health report to monitor writer exclusivity, expiry and verified enforcement on every expected resolver. This is an independent Linux agent extension. No other custom MKP is required.

## Installation

The initial 1.0.0 targets Checkmk 2.4.0p34 and 2.5.0p9. Use Python 3.11 or newer on the monitored host. The plug-in uses only the standard library. Install as the Checkmk site user from the extracted, verified release directory.

```sh
sha256sum -c dns_policy_status-1.0.0.mkp.sha256
mkp add dns_policy_status-1.0.0.mkp
mkp enable dns_policy_status 1.0.0
cmk-validate-plugins
mkp list
```

### Agent Bakery

In Setup, search for **DNS policy writer and enforcement collector (Linux)** under agent rules. Match only hosts with this role using folders, labels or explicit host conditions. Enable deployment and set an asynchronous interval of 10–60 seconds (default 30). Bake and sign the agent, roll it out through your existing agent update policy and check the installed version on one pilot host. A change to collection fields requires a new bake. Disabling the matching rule omits the files from the next build.

There is no password or API key in this rule.

### Manual agent installation

For sites without Agent Bakery, copy the following **from the site** under ~/local/share/check_mk/agents to the monitored Linux host.

| Site file | Destination on monitored host | Mode |
| --- | --- | --- |
| plugins/mk_dns_policy_status | /usr/lib/check_mk_agent/plugins/30/mk_dns_policy_status | 0755 |
| config/dns_policy_status.json | /etc/check_mk/dns_policy_status.json | 0644 or 0600 |

Use trusted root-owned directories and files. Only root or the agent account may own settings. Group or world write access, symbolic links on the final component and settings above 8192 bytes are rejected. Keep examples off active hosts until edited. Protect the agent transport with TLS. Output contains measurements and item identifiers. Do not put secrets or personal data in identifiers.

## Configuration

Set **Independent status report** to an absolute path in a trusted directory. A separate local producer must publish the complete report (up to 512 KiB) by atomic rename with mode 0600, owned by root or the agent account. No report is bundled or activated. Never give the checker TSIG credentials. The origin marker identifies the schema, not a signature. Trust depends on the protected producer and local file permissions.

**Minimum verified resolvers** defaults to one. **Required node names** is an optional baseline. New nodes in the nodes map appear automatically. A mandatory node missing from that map is critical. The original lab-live summary schema remains supported if no node details are required. Detailed reports must agree with the summary. Use Unix seconds on synchronized clocks. Refresh the report every minute and complete a separately timed block and withdrawal cycle before the configured proof age elapses. No stale evidence is carried forward.

For a redundant pair, set minimum_nodes to 2, put both stable identities in the required_nodes list and have the producer report both in nodes. Update the baseline when adding or retiring a required resolver. Discovering a new node does not make it mandatory. Keep a single active writer during failover. Have the independent producer time installation and withdrawal, validate propagation and collect evidence of the expected policy hits. A polling interval cannot establish a tight enforcement deadline. The report contract can stay unchanged as long as that evidence is summarized per resolver.

Example structure with intentionally expired timestamps:

```json
{
  "origin": "dns-policy-v1", "ts": 1700000010, "probe_ts": 1700000000,
  "writers": 1, "overdue": 0, "evidence_ok": true,
  "required_nodes": 1, "verified_nodes": 1, "controls_ok": true, "worst_seconds": 4,
  "nodes": {
    "east": {"frontend_ok": true, "backend_ok": true, "serial_ok": true,
             "controls_ok": true, "worst_seconds": 4}
  }
}
```

writers counts active writers across the deployment. overdue counts expired rules still present. evidence_ok requires complete current sensor evidence. required_nodes and verified_nodes count resolvers, independent of the number of addresses. Each node must pass frontend, local backend, expected serial and both unaffected and blocked controls. worst_seconds includes application and withdrawal, measured from authorization or expiry respectively. A delayed or missing node fails the aggregate even when another node is healthy. This package reads the report. It does not generate independent evidence or change policies.

Example of the nonsecret host configuration:

```json
{
  "report": "/run/dns-policy/health.json",
  "minimum_nodes": 1,
  "required_nodes": []
}
```

### Discovery and service parameters

Run the collector on the monitored host and look for the section `<<<dns_policy_status:sep(0)>>>`. Then check the raw agent output from the site and discover the new services. Replace HOST with the monitored host name.

```sh
# Monitored host
/usr/lib/check_mk_agent/plugins/30/mk_dns_policy_status
# Checkmk site
cmk -d HOST | grep -A1 '^<<<dns_policy_status:'
cmk -I HOST
cmk -nv HOST
```

In Setup use **Periodic service discovery** and **Automatically update service configuration** for these hosts. Add new services and keep vanished services for review. Review the first discovery and activate changes. A previously monitored item absent from a successful inventory goes CRIT. An absent section must also be covered by the Checkmk service for missing agent data. Do not automatically delete a security control on disappearance. A role rule must be assigned before first deployment. No network scans or global changes are performed.

| Service | State and measurements |
| --- | --- |
| DNS policy writer | Exactly one writer, no overdue rules and complete evidence are required. A violation is CRIT. A live producer and a trustworthy independent source of writer state are prerequisites. |
| DNS RPZ effect | Incomplete node coverage, negative control failures or a delay above 30 seconds are CRIT. A delay above 15 seconds is WARN. Requires a recent independent application and withdrawal cycle. |
| DNS policy node ITEM | Discover each node from the report or required list. Missing evidence, a failed probe, an unexpected serial or excessive delay is CRIT. Measurement age and delay thresholds are configured in Setup. |

Search Setup for **DNS policy writer and enforcement thresholds** to override host-level limits without rebaking. The state descriptions use defaults. Warning must be lower than critical. Alerts use strict greater-than comparisons.

| Setting | Default | Range |
| --- | ---: | --- |
| Maximum sample age in seconds | 180 | 30–86400 |
| Maximum report age in seconds | 120 | 10–3600 |
| Maximum proof age in seconds | 1800 | 10–86400 |
| Warning delay in seconds | 15 | 0–3600 |
| Critical delay in seconds | 30 | 0–3600 |

## Failure handling, migration and removal

A malformed, missing or stale observation produces UNKNOWN. Compare host clocks, sample age, permissions and the actual source first. A deadline of 4 seconds bounds collection. Errors do not expose raw data. Disable any former local check for the same service before discovery. This first native package has no saved-rule migration. Keep the prior configuration and archives for rollback.

To remove, disable deployment and rebake, or remove only these agent files on manually managed hosts. Retire associated credentials through their owner. Review vanished services and remove the host rules. As site user, run `mkp disable dns_policy_status 1.0.0` and `mkp remove dns_policy_status 1.0.0`. Reinstall the previous package and settings if rolling back.

## Validation

Run `python3 -m pytest -q dns_policy_status/tests` at the repository root. In a clean test site with the MKP installed run `python3 dns_policy_status/tests/test_dns_policy_status.py --installed` as site user. The latter uses actual Checkmk registration, rule forms, Bakery files, parsers, discovery, failure paths and metrics. The open editions validate the Bakery API, not commercial installer generation. A site-specific signed-agent rollout and the real data sources require separate acceptance.

<!-- code-derived-reference:start -->
## Code-derived operational reference

This section is generated from the canonical manifest and current source tree. Edit the code or manifest first, then run `python3 tools/ci/generate_package_reference.py --write` from the repository root.

### Installation

- Canonical package: `dns_policy_status` version `1.0.0`; minimum Checkmk version `2.4.0p34`; maximum asserted version: 2.5.99.
- Canonical manifest: `dns_policy_status/src/info`; it declares 8 packaged files.
- No committed MKP artifact is present; build and validate the package from `src/` before installation.
- No committed checksum file is present; do not distribute an unverified locally built artifact.
- Source under `src/` is authoritative; generated MKP files and this reference must match it.

### Configuration and components

- **Agent-based checks:** `src/dns_policy_status/agent_based/dns_policy_status.py`.
- **Rulesets:** `src/dns_policy_status/rulesets/dns_policy_status.py`.
- **Bakery:** `src/lib/python3/cmk/base/cee/plugins/bakery/dns_policy_status.py`.
- **Check manuals:** `src/dns_policy_status/checkman/dns_policy_effect`, `src/dns_policy_status/checkman/dns_policy_node`, `src/dns_policy_status/checkman/dns_policy_writer`.
- **Other packaged source:** `src/agents/config/dns_policy_status.json`, `src/agents/plugins/mk_dns_policy_status`.
- Registered check plug-in names: `dns_policy_effect`, `dns_policy_node`, `dns_policy_writer`.

### Validation

- Package-specific tests: `tests/test_dns_policy_status.py`.
- Any behavior change must update or add focused tests before the generated documentation is refreshed.

### Security

- No Checkmk password or secret form was detected in the current package source.
- Static analysis did not identify a supported direct remote-network client. This is not proof of network isolation; review extensionless and non-Python executables before deployment.

### Troubleshooting

- Emitted Checkmk sections detected in source: `dns_policy_status`.
- Verify deployment path, permissions, registration name, and the exact input/output contract represented by the source files above.
<!-- code-derived-reference:end -->
