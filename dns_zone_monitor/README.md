# DNS Zone Monitor

## Purpose and compatibility

Read-only forward and reverse DNS zone monitoring for Checkmk 2.4 and 2.5
(targets; clean-site validation is required before release). Supports standard
IN-class AXFR over TCP (including Microsoft DNS, BIND and compatible DNS servers)
and complete standard zone-file exports from other DNS implementations. Requires
dnspython in the Checkmk site Python environment. No DNS writes or automatic
baseline approval. A public DNS lookup cannot enumerate an arbitrary zone.

## Architecture, configuration and security

The special agent runs on the Checkmk server; configure **Setup > Agents >
Other integrations > DNS Zone Monitor** on a dedicated monitoring host.
Add 1–16 distinct zones, each with 1–8 ordered sources. The first is primary.
Use `axfr:192.0.2.53` (literal IPv4 or IPv6, TCP port 53) or
`file:example-export`. Sources must represent the same DNS view.
Allow AXFR only from the site and only for the chosen zones; use TSIG where
supported. No recursive resolver is used. Rule editing grants access to internal
authoritative servers and private site imports, so limit to trusted admins.
For Windows AD DNS, configure restricted zone transfers on each server or
provide a complete export using the packaged native PowerShell exporter and a trusted export
transport. Native DNS audit event ingestion, direct vendor APIs and Bakery
deployment are not implemented in this initial version. Standard zone-file
exports from provider APIs are accepted only when complete and authoritative;
snapshot differences cannot detect changes reverted between polls.

Site-user private storage: `~/var/check_mk/dns_zone_monitor` (0700).
Optional TSIG: create its `keys` subdirectory (0700) and a 0600 site-owned
JSON file named after the rule's key ID plus .json. The keys are name, secret
(base64 from the DNS administrator), and optional algorithm (hmac-sha256 by
default). Never paste actual credentials into Setup, command lines or Git.
One key applies to all AXFR sources in a zone; use file exports if separate
keys are necessary. TSIG authenticates transfers, but does not encrypt DNS
data. Use a protected network or encrypted tunnel as needed.
For file exports, create the `imports` subdirectory (0700); securely stage a
complete standard DNS zone file as `<id>.zone` (0600, site-owned) and atomically
rename into place only after successful export. The configured maximum age
defaults to 900 seconds. Includes and GENERATE directives are disabled.
DNS inventory and check details contain sensitive DNS values: limit site,
inventory, state and backup access. Do not send production data to public GitHub.

Optional protection/muting uses shell-style glob patterns on lower-case absolute
names with trailing dots, e.g. `dc*.example.test.`. Protected RRset changes are
CRIT; other changes WARN unless muted by owner pattern or uppercase RR type.
Serial-only SOA progression is muted unless protected. TTL and all RDATA changes
are retained. Dynamic DHCP entries can be explicitly muted by name; AXFR does
not expose Microsoft aging timestamps. No automatic DHCP classification.
Replication is WARN for a configurable 300-second grace period, then CRIT.
Resolution is disabled by default; enable up to 1000 direct authoritative TCP
queries per zone per cycle. Delegation/glue and DNSSEC proof records are excluded
from active comparison but included in snapshots. A bounded incomplete run is
UNKNOWN; no silent claim of complete validation. No DNSSEC chain validation.

## Windows native export without AXFR

The packaged `deployment/Export-DnsZoneMonitor.ps1` runs on a Windows DNS
server with the DnsServer module and DNS export permissions. It validates the
zone type, checks the SOA serial before/after export, normalizes the exported
master file to UTF-8, and replaces the local output atomically. Copy the script
from the installed add-on directory to the DNS server. Before scheduling it,
create a private Windows directory with an ACL restricted to the service
identity and administrators (the script does not change Windows ACLs).
For example, on the DNS server:

```powershell
.\Export-DnsZoneMonitor.ps1 -Zone example.test -ExportId dns-a -OutputDirectory C:\DNSMonitorExports
```

Use an existing authenticated, encrypted file transport with least privilege
to copy the completed file into the site import directory as `dns-a.zone`.
Preserve the exporter modification time and atomically rename after successful
transfer; do not renew timestamps for old data. Schedule export and transfer
within the configured age limit. Use a distinct export ID for each server.
The script does not create a scheduled task or grant access. Windows DNS
policies/zone scopes beyond the exported default view and audit events between
exports are not covered. Validate the output on each target Windows version.

## Install, discover and approve

Download the validated MKP and checksum from the repository release and run
`sha256sum --check dns_zone_monitor-1.0.0.mkp.sha256` on the Checkmk server.
As site user install/enable using Setup or the supported mkp commands for the
site version. Set up the rule, activate changes, and discover services with
`cmk -II <monitoring-host>`; inspect output using `cmk -d <monitoring-host>`.
Enable HW/SW inventory for the host if desired. Five services per zone cover
collection, integrity, changes, replication and resolution; metrics include
record count, changed RRset count and query count.

First successful observation is WARN until explicitly approved. On the site
server as the site user, inspect private state:
```bash
~/local/lib/python3/cmk_addons/plugins/dns_zone_monitor/libexec/agent_dns_zone_monitor --host dns-monitor --inspect example.test.
```
Review the current hash, complete records, history and consistency. Approve only
the exact reviewed hash (within 300 seconds by default):
```bash
~/local/lib/python3/cmk_addons/plugins/dns_zone_monitor/libexec/agent_dns_zone_monitor --host dns-monitor --approve example.test. --hash <reviewed-sha256>
```
The command rejects outdated, divergent or racing observations. Acknowledging a
Checkmk notification does not approve any changes. Inspect also exports the
full canonical snapshot as JSON. State is versioned, locked and atomically
updated. History retains up to 30 transitions/approvals, reduced if the 96 MiB
per-zone cap requires it; back up the private state for longer retention.

## Failure behavior and troubleshooting

Transfers require apex SOA/NS and valid AXFR completion, bounded to 20,000
records and 16 MiB per snapshot. Site-side collection has a shared 45-second
budget per rule and a 32 MiB aggregate output cap. Set Checkmk datasource timeout appropriately and distribute
large deployments over monitoring hosts. Any missing source fails the
collection; existing baseline/history is preserved and approval is disabled until a successful observation. No partial snapshots.
Inspect permissions, source addresses, TSIG setup, file age and zone transfer
ACLs. Missing/stale data cannot appear as zero changes: collection is CRIT,
dependent services UNKNOWN. Checkmk service observation freshness is 300 seconds.
No automatic import of earlier history. Do not use the plugin as a substitute
for a DNS audit log or backup.

## Upgrade, removal and evidence

Retain private state and site configuration in backups. Schema version 1 is
explicit; unsupported state versions fail closed. Remove rules, rediscover
services, remove the MKP via Setup or mkp, then revoke transfer permissions and
securely archive/remove the private state and export/TSIG files. Restore from
backup for rollback, not from stale monitoring output.

Focused tests cover canonicalization, unknown types, mutation/TTL/serial
classification, exact approval, failure preservation, and configuration bounds.
Live Windows/BIND and provider integration must be validated in the target
environment; this repository contains synthetic fixtures only.

<!-- code-derived-reference:start -->
## Code-derived operational reference

This section is generated from the canonical manifest and current source tree. Edit the code or manifest first, then run `python3 tools/ci/generate_package_reference.py --write` from the repository root.

### Installation

- Canonical package: `dns_zone_monitor` version `1.0.0`; minimum Checkmk version `2.4.0p5`; maximum asserted version: 2.5.99.
- Canonical manifest: `dns_zone_monitor/src/info`; it declares 6 packaged files.
- No committed MKP artifact is present; build and validate the package from `src/` before installation.
- No committed checksum file is present; do not distribute an unverified locally built artifact.
- Source under `src/` is authoritative; generated MKP files and this reference must match it.

### Configuration and components

- **Agent-based checks:** `src/dns_zone_monitor/agent_based/dns_zone_monitor.py`.
- **Server-side calls:** `src/dns_zone_monitor/server_side_calls/special_agent.py`.
- **Rulesets:** `src/dns_zone_monitor/rulesets/special_agent.py`.
- **Executables:** `src/dns_zone_monitor/libexec/agent_dns_zone_monitor`.
- **Check manuals:** `src/dns_zone_monitor/checkman/dns_zone_monitor`.
- **Other packaged source:** `src/dns_zone_monitor/deployment/Export-DnsZoneMonitor.ps1`.
- Registered special-agent names: `dns_zone_monitor`.
- Registered check plug-in names: `dns_zone_monitor`.

### Validation

- Package-specific tests: `tests/test_dns_zone_monitor_check.py`, `tests/test_dns_zone_monitor_core.py`.
- Any behavior change must update or add focused tests before the generated documentation is refreshed.

### Security

- No Checkmk password or secret form was detected in the current package source.
- Static analysis did not identify a supported direct remote-network client. This is not proof of network isolation; review extensionless and non-Python executables before deployment.

### Troubleshooting

- Emitted Checkmk sections detected in source: `dns_zone_monitor`.
- For special agents, inspect the generated command without exposing secrets, run it as the site user, and verify that every emitted section has a matching parser/check registration.
<!-- code-derived-reference:end -->
