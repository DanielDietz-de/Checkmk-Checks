# DNS response content probe

<!-- compatibility-badges:start -->
![Checkmk min](https://img.shields.io/badge/Checkmk%20min-2.4.0p34-2f4f4f) ![packaged](https://img.shields.io/badge/packaged-2.5.0p9-blue) ![usable until](https://img.shields.io/badge/usable%20until-2.5.99-green)
<!-- compatibility-badges:end -->

Check four controlled DNS names over both UDP and TCP, including the policy response and an unaffected neighbour. This is an independent Linux agent extension. No other custom MKP is required.

## Installation

The initial 1.0.0 targets Checkmk 2.4.0p34 and 2.5.0p9. Use Python 3.11 or newer on the monitored host. The plug-in uses only the standard library. Install as the Checkmk site user from the extracted, verified release directory.

```sh
sha256sum -c dns_content_probe-1.0.0.mkp.sha256
mkp add dns_content_probe-1.0.0.mkp
mkp enable dns_content_probe 1.0.0
cmk-validate-plugins
mkp list
```

### Agent Bakery

In Setup, search for **DNS response content probe collector (Linux)** under agent rules. Match only hosts with this role using folders, labels or explicit host conditions. Enable deployment and set an asynchronous interval of 10–60 seconds (default 30). Bake and sign the agent, roll it out through your existing agent update policy and check the installed version on one pilot host. A change to collection fields requires a new bake. Disabling the matching rule omits the files from the next build.

There is no password or API key in this rule.

### Manual agent installation

For sites without Agent Bakery, copy the following **from the site** under ~/local/share/check_mk/agents to the monitored Linux host.

| Site file | Destination on monitored host | Mode |
| --- | --- | --- |
| plugins/mk_dns_content_probe | /usr/lib/check_mk_agent/plugins/30/mk_dns_content_probe | 0755 |
| config/dns_content_probe.json | /etc/check_mk/dns_content_probe.json | 0644 or 0600 |

Use trusted root-owned directories and files. Only root or the agent account may own settings. Group or world write access, symbolic links on the final component and settings above 8192 bytes are rejected. Keep examples off active hosts until edited. Protect the agent transport with TLS. Output contains measurements and item identifiers. Do not put secrets or personal data in identifiers.

## Configuration

**Controlled DNS targets** accepts 1–4 unique private IPv4 resolver and zone combinations. Use only a delegated or private canary namespace you control. No endpoint is inferred from traffic. Specify the service name, server, zone, expected IPv4 address and the expected state of the signal branch. The zone can be a private test suffix or a controlled subdomain of a real domain. No customer suffix is embedded.

For a redundant pair, configure both permitted endpoints on each intended measurement host. For additional sites or more than four targets, split the probe scope across hosts. Keep the positive and negative controls stable. The fixed A and NXDOMAIN checks cover the continuous canary. Validate DNSSEC, directory service records, IPv6, other query types and load separately during acceptance. Templates need adjustments only for a different control contract or destination type.

For every target, create matching wildcard A records under ok, neighbor and signal. Leave absent undefined. Do not define an apex wildcard. Each run uses a random 12-digit hexadecimal token. The collector issues one recursive A query for each name on both UDP and TCP port 53, with no fallback or retry. Each query has a one-second deadline. There is no benchmark mode.

| Name below the controlled zone | Expected answer |
| --- | --- |
| proof-TOKEN.ok | Exactly the configured IPv4 |
| TOKEN.neighbor | Exactly the configured IPv4 |
| TOKEN.absent | NXDOMAIN |
| TOKEN.signal | The configured IPv4 or NXDOMAIN if blocked is selected |

Use a permanently controlled positive or negative canary. Do not rebake for each real policy event. Measure time-sensitive changes independently and feed them to dns_policy_status. The metrics include failed queries by transport and maximum elapsed milliseconds including TCP establishment. The probe checks DNS content, not whether the RPZ caused the observed answer.

Example of the nonsecret host configuration:

```json
{
  "targets": [
    {
      "name": "primary",
      "server": "192.168.56.11",
      "zone": "canary.example.test",
      "answer": "192.0.2.10",
      "blocked": false
    }
  ]
}
```

### Discovery and service parameters

Run the collector on the monitored host and look for the section `<<<dns_content_probe:sep(0)>>>`. Then check the raw agent output from the site and discover the new services. Replace HOST with the monitored host name.

```sh
# Monitored host
/usr/lib/check_mk_agent/plugins/30/mk_dns_content_probe
# Checkmk site
cmk -d HOST | grep -A1 '^<<<dns_content_probe:'
cmk -I HOST
cmk -nv HOST
```

In Setup use **Periodic service discovery** and **Automatically update service configuration** for these hosts. Add new services and keep vanished services for review. Review the first discovery and activate changes. A previously monitored item absent from a successful inventory goes CRIT. An absent section must also be covered by the Checkmk service for missing agent data. Do not automatically delete a security control on disappearance. A role rule must be assigned before first deployment. No network scans or global changes are performed.

| Service | State and measurements |
| --- | --- |
| DNS content ITEM | All eight answers must match. A wrong answer, timeout, transport failure or SERVFAIL is CRIT. NXDOMAIN is only valid for a designated negative probe or an intentionally blocked name. |
| DNS content targets | Discover one coverage service even when configuration is invalid. The target count is OK for one to four valid definitions. Check each item for response correctness. |

Search Setup for **DNS response content probe thresholds** to override host-level limits without rebaking. The state descriptions use defaults. Warning must be lower than critical. Alerts use strict greater-than comparisons.

| Setting | Default | Range |
| --- | ---: | --- |
| Maximum sample age in seconds | 180 | 30–86400 |
| Warning latency in milliseconds | 500 | 0–5000 |
| Critical latency in milliseconds | 1000 | 0–5000 |

## Failure handling, migration and removal

A malformed, missing or stale observation produces UNKNOWN. Compare host clocks, sample age, permissions and the actual source first. A deadline of 4 seconds bounds collection. Errors do not expose raw data. Disable any former local check for the same service before discovery. This first native package has no saved-rule migration. Keep the prior configuration and archives for rollback.

To remove, disable deployment and rebake, or remove only these agent files on manually managed hosts. Retire associated credentials through their owner. Review vanished services and remove the host rules. As site user, run `mkp disable dns_content_probe 1.0.0` and `mkp remove dns_content_probe 1.0.0`. Reinstall the previous package and settings if rolling back.

## Validation

Run `python3 -m pytest -q dns_content_probe/tests` at the repository root. In a clean test site with the MKP installed run `python3 dns_content_probe/tests/test_dns_content_probe.py --installed` as site user. The latter uses actual Checkmk registration, rule forms, Bakery files, parsers, discovery, failure paths and metrics. The open editions validate the Bakery API, not commercial installer generation. A site-specific signed-agent rollout and the real data sources require separate acceptance.

<!-- code-derived-reference:start -->
## Code-derived operational reference

This section is generated from the canonical manifest and current source tree. Edit the code or manifest first, then run `python3 tools/ci/generate_package_reference.py --write` from the repository root.

### Installation

- Canonical package: `dns_content_probe` version `1.0.0`; minimum Checkmk version `2.4.0p34`; maximum asserted version: 2.5.99.
- Canonical manifest: `dns_content_probe/src/info`; it declares 7 packaged files.
- No committed MKP artifact is present; build and validate the package from `src/` before installation.
- No committed checksum file is present; do not distribute an unverified locally built artifact.
- Source under `src/` is authoritative; generated MKP files and this reference must match it.

### Configuration and components

- **Agent-based checks:** `src/dns_content_probe/agent_based/dns_content_probe.py`.
- **Rulesets:** `src/dns_content_probe/rulesets/dns_content_probe.py`.
- **Bakery:** `src/lib/python3/cmk/base/cee/plugins/bakery/dns_content_probe.py`.
- **Check manuals:** `src/dns_content_probe/checkman/dns_content_coverage`, `src/dns_content_probe/checkman/dns_content_probe`.
- **Other packaged source:** `src/agents/config/dns_content_probe.json`, `src/agents/plugins/mk_dns_content_probe`.
- Registered check plug-in names: `dns_content_coverage`, `dns_content_probe`.

### Validation

- Package-specific tests: `tests/test_dns_content_probe.py`.
- Any behavior change must update or add focused tests before the generated documentation is refreshed.

### Security

- No Checkmk password or secret form was detected in the current package source.
- The source performs network or remote-system access. Keep timeouts bounded, validate responses, and prevent authenticated redirects or unintended environment-proxy use.

### Troubleshooting

- Emitted Checkmk sections detected in source: `dns_content_probe`.
- Verify deployment path, permissions, registration name, and the exact input/output contract represented by the source files above.
<!-- code-derived-reference:end -->
