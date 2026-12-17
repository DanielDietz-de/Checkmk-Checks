# PowerDNS Recursor and RPZ

<!-- compatibility-badges:start -->
![Checkmk min](https://img.shields.io/badge/Checkmk%20min-2.4.0p34-2f4f4f) ![packaged](https://img.shields.io/badge/packaged-2.5.0p9-blue) ![usable until](https://img.shields.io/badge/usable%20until-2.5.99-green)
<!-- compatibility-badges:end -->

Monitor Recursor DNS and cache counters plus the loaded serial, records and failed transfers of each discovered RPZ. This is an independent Linux agent extension. No other custom MKP is required.

## Installation

The initial 1.0.0 targets Checkmk 2.4.0p34 and 2.5.0p9. Use Python 3.11 or newer on the monitored host. The plug-in uses only the standard library. Install as the Checkmk site user from the extracted, verified release directory.

```sh
sha256sum -c powerdns_recursor-1.0.0.mkp.sha256
mkp add powerdns_recursor-1.0.0.mkp
mkp enable powerdns_recursor 1.0.0
cmk-validate-plugins
mkp list
```

### Agent Bakery

In Setup, search for **PowerDNS Recursor and RPZ collector (Linux)** under agent rules. Match only hosts with this role using folders, labels or explicit host conditions. Enable deployment and set an asynchronous interval of 10–60 seconds (default 30). Bake and sign the agent, roll it out through your existing agent update policy and check the installed version on one pilot host. A change to collection fields requires a new bake. Disabling the matching rule omits the files from the next build.

Provision the API key out of band in **/etc/check_mk/powerdns_recursor.key**. Use a single ASCII line, mode 0600, owned by root or the agent account. No key is accepted by the Bakery rule. Use a dedicated API listener and restrict local access. API requests are confined to 127.0.0.1 with a 1.5 second socket timeout, no redirects and no proxy. The API key never enters Checkmk agent output.

### Manual agent installation

For sites without Agent Bakery, copy the following **from the site** under ~/local/share/check_mk/agents to the monitored Linux host.

| Site file | Destination on monitored host | Mode |
| --- | --- | --- |
| plugins/mk_powerdns_recursor | /usr/lib/check_mk_agent/plugins/30/mk_powerdns_recursor | 0755 |
| config/powerdns_recursor.json | /etc/check_mk/powerdns_recursor.json | 0644 or 0600 |

Use trusted root-owned directories and files. Only root or the agent account may own settings. Group or world write access, symbolic links on the final component and settings above 8192 bytes are rejected. Keep examples off active hosts until edited. Protect the agent transport with TLS. Output contains measurements and item identifiers. Do not put secrets or personal data in identifiers.

## Configuration

The collector reads GET /api/v1/servers/localhost/statistics and /rpzstatistics from the loopback HTTP API. Enable statistics and use a read-only API where supported. The port defaults to 8082. Confirm that the deployed Recursor exposes both endpoints. **Required RPZ names** is an optional list of exact keys as returned by the API, independent of the authoritative origin. An empty list still discovers every zone. Add mandatory zones to detect absence on the first poll. Limit the list to 512 entries. The API limit is 1,024 zones and 2,000,000 bytes per response.

Counters cover questions, SERVFAIL, cache hits and misses. Rates use sample time and Checkmk's service value store. A reset establishes a new baseline. A failed transfer counter is cumulative. A matching serial alone does not establish a correct response. Use a separate controlled probe for verification. A failed zone endpoint is UNKNOWN on the main service. Successful observations from the other endpoint remain usable. See [RPZ statistics](https://doc.powerdns.com/recursor/http-api/endpoint-rpz-stats.html).

Example of the nonsecret host configuration:

```json
{
  "port": 8082,
  "required_zones": []
}
```

### Discovery and service parameters

Run the collector on the monitored host and look for the section `<<<powerdns_recursor:sep(0)>>>`. Then check the raw agent output from the site and discover the new services. Replace HOST with the monitored host name.

```sh
# Monitored host
/usr/lib/check_mk_agent/plugins/30/mk_powerdns_recursor
# Checkmk site
cmk -d HOST | grep -A1 '^<<<powerdns_recursor:'
cmk -I HOST
cmk -nv HOST
```

In Setup use **Periodic service discovery** and **Automatically update service configuration** for these hosts. Add new services and keep vanished services for review. Review the first discovery and activate changes. A previously monitored item absent from a successful inventory goes CRIT. An absent section must also be covered by the Checkmk service for missing agent data. Do not automatically delete a security control on disappearance. A role rule must be assigned before first deployment. No network scans or global changes are performed.

| Service | State and measurements |
| --- | --- |
| DNS Recursor | Valid counters are OK. Counters are cumulative since restart. The four per-second rates require two valid samples. A restart resets the baseline. This service does not classify an isolated SERVFAIL as an outage. |
| DNS RPZ ITEM | All loaded zones and each explicitly required zone are discovered by name. A missing zone is CRIT. The SOA serial, record count and cumulative failed transfers describe the local copy. Enforcement is measured separately. |

Search Setup for **PowerDNS Recursor and RPZ thresholds** to override host-level limits without rebaking. The state descriptions use defaults. Warning must be lower than critical. Alerts use strict greater-than comparisons.

| Setting | Default | Range |
| --- | ---: | --- |
| Maximum sample age in seconds | 180 | 30–86400 |

## Failure handling, migration and removal

A malformed, missing or stale observation produces UNKNOWN. Compare host clocks, sample age, permissions and the actual source first. A deadline of 5 seconds bounds collection. Errors do not expose raw data. Disable any former local check for the same service before discovery. This first native package has no saved-rule migration. Keep the prior configuration and archives for rollback.

To remove, disable deployment and rebake, or remove only these agent files on manually managed hosts. Retire associated credentials through their owner. Review vanished services and remove the host rules. As site user, run `mkp disable powerdns_recursor 1.0.0` and `mkp remove powerdns_recursor 1.0.0`. Reinstall the previous package and settings if rolling back.

## Validation

Run `python3 -m pytest -q powerdns_recursor/tests` at the repository root. In a clean test site with the MKP installed run `python3 powerdns_recursor/tests/test_powerdns_recursor.py --installed` as site user. The latter uses actual Checkmk registration, rule forms, Bakery files, parsers, discovery, failure paths and metrics. The open editions validate the Bakery API, not commercial installer generation. A site-specific signed-agent rollout and the real data sources require separate acceptance.

<!-- code-derived-reference:start -->
## Code-derived operational reference

This section is generated from the canonical manifest and current source tree. Edit the code or manifest first, then run `python3 tools/ci/generate_package_reference.py --write` from the repository root.

### Installation

- Canonical package: `powerdns_recursor` version `1.0.0`; minimum Checkmk version `2.4.0p34`; maximum asserted version: 2.5.99.
- Canonical manifest: `powerdns_recursor/src/info`; it declares 7 packaged files.
- No committed MKP artifact is present; build and validate the package from `src/` before installation.
- No committed checksum file is present; do not distribute an unverified locally built artifact.
- Source under `src/` is authoritative; generated MKP files and this reference must match it.

### Configuration and components

- **Agent-based checks:** `src/powerdns_recursor/agent_based/powerdns_recursor.py`.
- **Rulesets:** `src/powerdns_recursor/rulesets/powerdns_recursor.py`.
- **Bakery:** `src/lib/python3/cmk/base/cee/plugins/bakery/powerdns_recursor.py`.
- **Check manuals:** `src/powerdns_recursor/checkman/powerdns_recursor`, `src/powerdns_recursor/checkman/powerdns_recursor_rpz`.
- **Other packaged source:** `src/agents/config/powerdns_recursor.json`, `src/agents/plugins/mk_powerdns_recursor`.
- Registered check plug-in names: `powerdns_recursor`, `powerdns_recursor_rpz`.

### Validation

- Package-specific tests: `tests/test_powerdns_recursor.py`.
- Any behavior change must update or add focused tests before the generated documentation is refreshed.

### Security

- No Checkmk password or secret form was detected in the current package source.
- Static analysis did not identify a supported direct remote-network client. This is not proof of network isolation; review extensionless and non-Python executables before deployment.

### Troubleshooting

- Emitted Checkmk sections detected in source: `powerdns_recursor`.
- Verify deployment path, permissions, registration name, and the exact input/output contract represented by the source files above.
<!-- code-derived-reference:end -->
