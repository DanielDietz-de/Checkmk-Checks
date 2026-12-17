# DNS Zone Monitor

<!-- compatibility-badges:start -->
![Checkmk min](https://img.shields.io/badge/Checkmk%20min-2.4.0p5-2f4f4f) ![packaged](https://img.shields.io/badge/packaged-2.5.0p9-blue) ![usable until](https://img.shields.io/badge/usable%20until-2.5.99-green)
<!-- compatibility-badges:end -->

## Purpose and supported scope

The primary use case is **independent monitoring of externally hosted DNS when
the provider's management interface or API is unavailable**. The special agent
runs on the Checkmk site and checks authoritative DNS answers against a
persistent, explicitly approved local reference. Direct checks continue when
AXFR is refused, live exports are stale, or public delegation discovery fails.

The plugin uses standard DNS through `dnspython`. It does not invoke `dig`,
use a provider API, or require access to a provider's control panel. Initial
record discovery and Setup approval work without a mandatory zone file. A successful
AXFR adds a complete current zone inventory. Without AXFR, the plugin can verify
known owner/type pairs and all values in those RRsets; it cannot prove that
arbitrary new names or unqueried record types do not exist. This limitation is
reported by the Coverage service.

Targets are Checkmk 2.4 and 2.5 using Check API V2, Rulesets API V1 and Server-side
Calls API V1. Consult the current canonical `src/info` compatibility bounds and
the exact pull request/release validation before installing. The Checkmk site
Python environment must include `dnspython`; there is no separate runtime Python
environment or provider SDK to install. All DNS reads are read-only.

## How external monitoring works

For each configured zone, the collector independently maintains the following
evidence:

1. **Approved DNS reference.** A complete, trusted zone export can be staged and
   approved locally, including an older known-good export. Successful public
   DNS collection is not a prerequisite. Normal polling never approves changes
   or replaces this reference. If no approved reference exists, initial discovery
   automatically stages a candidate from a complete consistent transfer/export or
   a clearly labelled partial discovery of authoritative answers.
2. **Public delegation.** Standard DNS discovery follows the public hierarchy
   and obtains parent NS, DS, glue and authoritative server addresses. This has
   its own approved reference. Previously approved endpoints and explicitly
   pinned IP addresses remain query targets alongside newly discovered ones.
3. **Direct authoritative answers.** The collector queries eligible known
   owner/type pairs at the selected endpoints with recursion disabled. Expected
   values always come from the approved reference. It compares all canonical
   RRset values and TTLs, without following an attacker-supplied CNAME or using
   a recursive resolver's cache.
4. **Optional complete collection.** After direct checks, a separate time budget
   is used for AXFR or explicitly configured live zone-file imports. A failed
   transfer cannot consume the direct-query budget or suppress direct findings.

Direct answers detect replacements, additions within known RRsets, and
authoritatively proven deletions. Transport errors, SERVFAIL, refusal, malformed
responses and missing authoritative evidence are failures to verify; they are
not treated as deleted records. Parent-side child delegations need different
DNS evidence from ordinary authoritative records. Glue, data below child-zone
delegations or DNAMEs, and volatile DNSSEC proof/signature records have explicit
direct-query exclusions. Complete AXFR snapshots still retain their records.

The collector keeps source-specific findings. A previously observed difference
does not disappear merely because a later query times out. Matching evidence
from the same source and RRset, or explicit baseline approval, resolves the
finding. The Changes count can therefore include the same RRset from several
servers or collection sources. It is not a unique-owner count.

## Installation on the Checkmk server

Use the repository's validated MKP and matching checksum. For an unmerged
change, use artifacts from that pull request's successful repository validation
workflow. Generated release artifacts are published by the existing release
pipeline; source files alone do not constitute a validated release.

On the Checkmk server, verify the downloaded checksum. Replace `VERSION` with
the version from the downloaded package's file name:

```bash
sha256sum --check dns_zone_monitor-VERSION.mkp.sha256
```

Install and enable the MKP through Checkmk Setup or the supported `mkp`
commands as the site user. This does not deploy anything to production DNS
servers, change DNS records, grant AXFR permissions, create rules or approve a
reference.

The entry point is installed at:

```text
~/local/lib/python3/cmk_addons/plugins/dns_zone_monitor/libexec/agent_dns_zone_monitor
```

Its adjacent helpers implement private state and full collection
(`dns_zone_core.py`), external monitoring (`dns_zone_external.py`), direct
queries (`dns_zone_probe.py`) and public delegation discovery
(`dns_zone_delegation.py`), and bounded initial record discovery
(`dns_zone_discovery.py`). Check and inventory logic run in Checkmk; no
privileged DNS agent is required for public external monitoring.

## Configure external DNS monitoring in Setup

Create a dedicated Checkmk monitoring host and configure **Setup > Agents >
Other integrations > DNS Zone Monitor**. Enable the special-agent data source
for the host and add one or more zones. The host name used in the CLI below
must exactly match this Checkmk host: private references are scoped by host and
zone.

| Field | Default and behavior |
|---|---|
| DNS zone | Required; forward or reverse DNS name. Up to 16 distinct zones per rule. |
| Monitoring mode | `external`: direct reference checks continue independently of full collection. `zone` selects the original transfer/import-first workflow. |
| Discover public authoritative servers and delegation | Enabled. Disable for private DNS zones and supply explicit query-server IPs. |
| Pinned authoritative server IP addresses | Optional list of up to 16 literal IPv4/IPv6 addresses, independent of AXFR. |
| Optional complete zone sources | Up to 8 distinct `axfr:IP` or `file:export-id` values. If omitted in external mode with transfers enabled, the collector tries AXFR at discovered/pinned targets, subject to its transfer bound. |
| TSIG key file ID | Optional reference to a private key file. Contains no secret. Used for explicitly configured AXFR sources. |
| State for detected DNS content changes | CRIT for external monitoring. WARN is selectable. |
| Protected owner patterns | Changes always CRIT; protection takes precedence over muting. |
| Muted owner patterns / RR types | Keep changes in the history while suppressing content alerts for those patterns/types. |
| Replication grace | 300 seconds; direct-answer or complete-AXFR disagreement is WARN during grace and CRIT afterwards. Incomplete follow-up collection retains the timer; full agreement clears it. |
| Maximum export age | 900 seconds for live file imports; range 1–86,400. Does not expire an approved reference. |
| Maximum authoritative queries per zone | 20,000; range 1–200,000 in external mode. The budget counts RRset/server pairs. |
| Timeout per DNS query | 2 seconds; range 0.2–10. |
| Direct-query time budget per zone | 45 seconds; range 5–300. |
| Full-zone collection budget per zone | 8 seconds; range 1–60. Independent of direct queries. |

| Automatically discover the initial reference | Enabled. Freeze a candidate; never approve it automatically. |
| Additional discovery names and RR types | Optional; up to 128 in-zone names and 32 DNS types. Relative names are resolved inside the zone. |
| Additional DKIM selectors | Up to 32; common selectors are also queried. |
| Classical NSEC hints | Enabled, bounded; never treated as proof of complete or authenticated enumeration. |
| Public CT hints (crt.sh) | Disabled by default; opt-in sends the public zone name to a third party via HTTPS. |
| Discovery time/query budget | 45 seconds (5–120); 4,000 DNS queries (100–12,000), separate from ongoing verification. |
| Stage/refresh candidate | Optional unique request ID, for example a change ticket. A new successful request creates a fresh frozen candidate. |
| Trusted reference file ID | Optional private historical export; requires a new request ID. |
| Approve reviewed baseline | Exact one-time code from Baseline service and candidate inventory; 24-hour review window. |
| Accept PARTIAL reference coverage | Disabled by default. Explicit consent required in addition to the code; cannot downgrade a complete reference. |
| Approve reviewed delegation | Separate exact one-time code; requires fresh complete parent discovery. |

An external configuration needs an approved local reference and usable
authoritative targets. Automatic public discovery can supply those targets;
explicit pins remain useful during a delegation outage. All configured sources
must represent the same DNS view. The union of pinned, approved and discovered
targets has a 64-endpoint bound; hitting the bound is reported as incomplete
coverage. Automatic AXFR attempts are limited to eight targets.

Owner patterns are shell-style globs against lower-case absolute names,
including the trailing dot, for example `mail.example.org.` or
`dc*.example.org.`. RR-type muting uses uppercase type names. Serial-only SOA
progression is muted unless its owner is protected. The plugin never uses an
unchanged SOA serial as a reason to skip direct verification. DNSSEC signature
refreshes and dynamic client records need an intentional policy; there is no
automatic classification of DHCP registrations or Microsoft aging timestamps.

The listed independent query/collection budgets apply to external mode.
Configure the Checkmk special-agent/data-source timeout to cover discovery,
direct checks and collection for all zones in the rule, including the additional initial or explicitly requested record-discovery budget. Public discovery has
a separate allowance of up to 15 seconds per zone. The collector runs up to four zones concurrently; each zone uses at most eight
DNS query workers. Distribute large or slow zones over several monitoring
hosts. Keep total collection comfortably below the 300-second observation
freshness limit: increasing the datasource timeout alone does not make old
observations fresh. Choose the polling interval through normal Checkmk service
scheduling; do not set it longer than the observation-freshness policy without
accounting for the resulting stale-data state.

## Per-zone transport and AXFR policies (1.2.0)

Use **External DNS** for these options. Omitting both fields keeps the 1.1.0
defaults, service identities, approvals and state. No reapproval is needed.
Complete zone collection mode retains its original mandatory input contract
and rejects non-default settings. Remove the new rule fields before downgrading.

**DNS transport policy** selects destination addresses throughout public DNS
discovery, direct comparisons, record discovery and AXFR. It never removes A,
AAAA, glue or other records from the reference or delegated address comparison.
The optional HTTPS CT lookup is separate from the DNS transport selection.

| Setup choice | Behavior |
|---|---|
| Dual Stack - Strict (default) | Check all selected endpoints. Direct failures alert. |
| IPv4 only / IPv6 only | Use only the selected family. A known NS with exclusively excluded addresses leaves checks incomplete. |
| Dual Stack - Best effort | Attempt both. Tolerate a wholly unreachable endpoint only when complete public delegation maps every affected NS to a fully responding opposite-family endpoint. Unmapped pins, invalid answers, partial failures and budget exhaustion still matter. |

For a public split-DNS zone on an IPv4-only site choose **IPv4 only** and
keep public discovery enabled. Leave internal resolver IPs out of the rule.
Permit direct outbound UDP/TCP 53 from that site. Verify an AAAA value against
your public zone data before approval. The check cannot assess connectivity
from the excluded family. Skipped transports do not clear retained differences.

**Zone transfer policy** controls Collection separately from direct probes.

| Setup choice | Behavior |
|---|---|
| Default (legacy) | Unavailable transfers warn. |
| Required | Missing, failed or inconsistent requested transfers are CRIT. Supply explicit AXFR sources or leave sources empty for automatic selection. |
| Optional | An unsigned REFUSED response, connection refusal or timeout is informational. Invalid transfers, credential problems and failed local imports still warn. |
| Disabled | Never request AXFR, including explicit targets. Configured file imports and direct queries remain active. |

Explicit AXFR IPs remain direct targets subject to the transport policy.
A required explicit transfer excluded by address family fails. Optional
transfer status cannot suppress a direct change. Coverage continues to distinguish
known records from full live enumeration. A partial baseline remains WARN.
For best effort the expected count excludes only proven redundant outages.
Availability reports selected and excluded endpoints, redundant outages and
NS names without an eligible address. See inventory `networking.dns_zone_policies`
and metrics `dns_zone_selected`, `dns_zone_excluded`, `dns_zone_redundant_outages`,
`dns_zone_missing_ns`. A successful Collection with AXFR disabled does not
indicate that a whole zone was transferred.

## First discovery and approval entirely in Checkmk Setup

1. Install the MKP, create a dedicated host, and add an external-mode DNS Zone
   Monitor rule. Configure the zone name. Enable public authority discovery
   (default); for private DNS pin the server IPs and disable public discovery.
2. Enable HW/SW inventory for this monitoring host and activate changes.
   Run service discovery and an initial HW/SW inventory check. The special
   agent first attempts a complete AXFR or configured export. If no consistent
   complete snapshot is available, it discovers records directly over DNS.
3. Open the **Baseline** service details and the host's **HW/SW inventory**
   under Networking. The paths `networking.dns_zone_candidates` and
   `networking.dns_zone_candidate_changes` show the frozen candidate and
   differences from a previously approved reference, including old and new
   values. Verify that every reviewed row has the same candidate hash/code
   displayed by the Baseline service. Do not approve from a stale inventory
   or during a provider incident without checking against trusted information.
4. Edit the same zone rule in Setup, paste the exact **Setup approval code**
   into **Approve reviewed baseline (one-time code)** and, only for a partial
   reference, explicitly select **Accept PARTIAL reference coverage**. Save
   and activate changes; the next special-agent execution applies that exact
   candidate under the site lock and immediately verifies public answers.
   No SSH or separate custom Web endpoint is required. The code is not a
   credential and does not grant rule-edit permission; restrict Setup and
   DNS inventory access to authorized operators. The approval history records
   the source (Setup/CLI), scope, exact content hash and time.
5. For public DNS, review `networking.dns_delegation_candidates` (parent NS,
   DS, glue, addresses) and paste its independent **Setup delegation approval
   code** into the delegation approval field. Activate changes. Delegation
   approval requires a fresh complete matching observation.
6. Re-run the checks and inventory. The approved candidate becomes the
   reference inventory (`approved_baseline` or
   `approved_partial_baseline`). The pending candidate disappears. Old
   codes in saved rules cannot approve new candidates; remove the consumed
   code fields after approval to keep the rule clear.

If a complete zone export is available, stage it via Setup instead: place it
in the site's private imports directory (see below), enter its file ID and a
new staging request ID. Leave the existing approved baseline active. For a
new discovery candidate after a DNS change, enter a different staging request
ID (and clear the optional file ID for DNS discovery). Review the new candidate
and diff, then enter its newly issued code. Requests are consumed only on
successful staging. Candidate records are frozen until explicit restaging;
a stale or unmatched code cannot approve a different candidate. A 24-hour
expired code requires a new staging request. Legacy complete-zone mode keeps
its CLI-based approval; use external mode with pinned addresses to use the
new Setup workflow on private zones.

### What record discovery can and cannot establish

Without AXFR, the collector asks known owner/type combinations directly at
the selected authoritative endpoints, without recursion. It checks the apex,
common service names, conventional SPF/DKIM/DMARC and other mail-security
locations, operator-supplied names/types/selectors, and in-zone targets
learned from MX/NS/SRV/CNAME/SOA and similar records. DNSSEC NSEC links can
supply bounded additional name/type hints. With explicit opt-in, crt.sh
Certificate Transparency results provide name hints only: certificate
presence does not prove DNS data exists. The HTTPS request uses a fixed
endpoint, TLS validation, no redirect and bounded response. An isolated
worker process enforces a three-second overall deadline, including DNS
resolution, connection, TLS, headers and body. Failed hint sources never disable baseline verification.

The candidate includes only positive RRsets with agreeing usable authoritative
answers, and requires at least usable apex SOA and NS. Missing endpoints,
query failures, omitted names, wildcard ambiguities, conflicting responses,
discovery limits and optional hint outcomes are reported. Inferred names
identical to a discovered wildcard are conservatively omitted unless supplied
by the operator, already monitored or hinted by NSEC. This is not a general
wildcard existence proof. No guessed name, certificate result or NSEC hint
becomes a reference record without a direct DNS answer. Conflicting answers
are excluded and reported as CRIT; partial approval is blocked until
disagreement is resolved or a trusted complete reference is staged. A
nonresponding endpoint permits only partial staging with explicit missing
evidence. The candidate is always PARTIAL without a complete transfer or
trusted complete file, even if an apparent NSEC cycle closes.

A partial reference cannot establish unknown owners/types; known negative
answers are discovery evidence, not independently monitored absent RRsets.
It remains WARN at Baseline and at best WARN at Coverage. During a refresh
of a partial reference, previously monitored RRsets must all be conclusively
rechecked before a replacement is staged. A timeout, disagreement or retention-limit truncation cannot
silently shrink coverage. Positive observations of previously monitored RRsets
(or a directly proven CNAME replacement) must actually survive in the frozen
candidate; otherwise the refresh is rejected. A complete approved reference cannot be replaced
by partial discovery. When complete live snapshots become available later,
records outside a partial reference are unreviewed, not proven additions
since its creation; they remain visible as differences until an explicitly
approved complete reference replaces it. Approving a refreshed partial
reference resolves only reviewed RRsets with matching evidence; findings
for unreviewed names/types and unreviewable overflow evidence remain active
until conclusive evidence or complete-reference approval resolves them.

## Establish a trusted local DNS reference

Use an independently reviewed, complete standard zone file. A known-good
backup or a reference maintained outside the DNS provider is suitable. A
currently retrieved provider export must be reviewed before it is treated as
trusted, particularly during an incident.

On the Checkmk server, as the site user, create private storage:

```bash
install -d -m 0700 "$OMD_ROOT/var/check_mk/dns_zone_monitor"
install -d -m 0700 "$OMD_ROOT/var/check_mk/dns_zone_monitor/imports"
```

Place the reviewed file in
`$OMD_ROOT/var/check_mk/dns_zone_monitor/imports/example-reference.zone`,
owned by the site user with mode 0600. The plugin refuses symlinks, non-regular
files, foreign owners and group/world-accessible input files. Export IDs use
letters, digits, dot, underscore and hyphen and must start with an alphanumeric
character.

Set a shell variable for the installed entry point, then stage the reference:

```bash
dns_zone_agent="$OMD_ROOT/local/lib/python3/cmk_addons/plugins/dns_zone_monitor/libexec/agent_dns_zone_monitor"
"$dns_zone_agent" --host dns-monitor --stage-baseline example.org. --file example-reference
"$dns_zone_agent" --host dns-monitor --inspect example.org.
```

Staging parses the whole zone, normalizes it and creates an approval candidate.
It prints the canonical SHA-256 hash and record count. The import file's age is
irrelevant here because it supplies the desired reference, not a claim about
current public DNS. Staging never changes an already approved reference.

Review the staged records and provenance from `--inspect`. Replace
`REVIEWED_SHA256` below with the exact staged hash, then approve:

```bash
"$dns_zone_agent" --host dns-monitor --approve example.org. --hash REVIEWED_SHA256
```

Approval requires the exact recently staged candidate, within 300 seconds by
default. `--max-age` accepts 1–3600 seconds. A wrong hash, changed candidate,
expired candidate or invalid persisted identity is rejected. Restage and review
if necessary. Once approved, the reference persists across process restarts,
AXFR refusal, provider-management outages and stale live exports.

If no explicit import candidate exists, `--approve` can also approve an exact
recent complete observation from the original collection workflow, but only
when every requested source was successfully collected and consistent. A staged
partial discovery candidate can only become a partial baseline with the explicit
`--allow-partial` CLI option or the corresponding Setup consent, and cannot
replace a complete approved reference. Conflicting discovery evidence blocks
partial approval.

`--inspect` exports private state as JSON, including records, approvals,
observed findings and retained history. Treat it as sensitive DNS configuration.
Acknowledging a Checkmk notification does not approve any reference.

## Approve parent delegation separately

After a successful public discovery, inspect the zone's
`delegation_candidate`. Review its parent NS, DS, glue and server addresses
against the intended delegation and independently known infrastructure.
Approval of zone contents does not approve a delegation change.

Use the exact reviewed delegation hash:

```bash
"$dns_zone_agent" --host dns-monitor --approve-delegation example.org. --hash REVIEWED_DELEGATION_SHA256
```

Delegation approval has the same default 300-second freshness window and
requires complete recent discovery evidence. It does not overwrite the DNS
content reference. Old approved endpoints remain in the monitoring target
union while a changed delegation is investigated.

A DS comparison detects changes in the parent trust configuration.
The plugin does **not** cryptographically validate the complete DNSSEC chain.
The presence of DNSSEC records, the DO request bit or matching DS data must not
be interpreted as proof that the returned zone content is legitimate.

## Checkmk services, metrics and inventory

Activate changes and run service discovery on the monitoring host. On the
Checkmk server as the site user, diagnostic commands are:

```bash
cmk -d dns-monitor
cmk -II dns-monitor
```

These commands can print DNS values. Store or share diagnostic output only
after sanitizing it. A correctly configured external zone discovers nine
services named `DNS Zone <absolute-zone-name> <kind>`:

| Kind | What it establishes |
|---|---|
| Collection | Availability of complete AXFR/live-import evidence. A failed transfer defaults to WARN and does not stop independent content checks. |
| Integrity | Approved-reference integrity based on direct answers and available full-snapshot evidence. A known CRIT finding is preserved despite other missing evidence. |
| Changes | Source-specific observed differences, including retained unresolved findings. |
| Replication | Consistency of available authoritative answers; a single endpoint cannot prove cross-server consistency. |
| Resolution | Completed direct baseline comparisons, independently of collection success. |
| Availability | Authoritative endpoints providing usable answers and failed DNS queries. This is more than a TCP-connect test. |
| Delegation | Parent NS, DS, glue and server-address comparison against its own approved reference. |
| Coverage | Completed/expected known-RRset queries, exclusions and whether complete live enumeration is available. |
| Baseline | Availability, identity and provenance of the persistent approved DNS reference. |

With default policies, a healthy approved reference and refused AXFR, Integrity and Resolution
can report successful known-record checks while Collection and Coverage warn
about missing full-zone enumeration. A changed known MX, A, TXT or other RRset
still raises CRIT by default in that situation. Without an approved baseline,
content status is UNKNOWN; the service cannot honestly report zero changes.

Coverage is OK only when the approved reference is complete, the direct pass
is complete and complete public AXFR coverage is available for all monitored targets. Completing every known
query without whole-zone enumeration is WARN. Budget exhaustion, unavailable
answers or omitted targets make coverage UNKNOWN. A live local export is not
proof that the public nameservers contain no additional names or types.

Metrics include `dns_zone_records`, `dns_zone_changed_rrsets`,
`dns_zone_queries`, `dns_zone_checked_rrsets` and
`dns_zone_expected_rrsets`. Enable Checkmk HW/SW inventory if desired.
Inventory prefers the approved reference and labels rows as
`approved_baseline` or `approved_partial_baseline` with the original approval
timestamp. Pending candidates and their diff/delegation are separate tables,
not approved inventory. If no approved
reference exists, a current complete observation can be labelled
`live_snapshot`. Direct fragments are never advertised as a complete
inventory; old live snapshots are not relabelled as fresh.

## Optional AXFR, live file imports and Windows export

For AXFR, allow TCP DNS transfers from the monitoring site only. A source
`axfr:192.0.2.53` uses that literal IPv4/IPv6 address on TCP port 53.
A transfer is accepted only with valid completion, apex SOA/NS, supported class,
and the record/size bounds. Canonicalization includes TTL and all IN record
types, including unknown types represented by their wire data.

For optional TSIG, create
`$OMD_ROOT/var/check_mk/dns_zone_monitor/keys` with mode 0700. Put a 0600,
site-owned `<key-id>.json` there with fields `name`, `secret` (base64 key
from the DNS administrator), and optional `algorithm` (default
`hmac-sha256`). Configure only the ID in Setup. One zone key applies to its
explicit AXFR sources; automatic AXFR attempts do not transmit that key to
newly discovered servers. TSIG authenticates DNS transfers; it does not
encrypt their contents.

A live `file:export-id` source reads `imports/export-id.zone`. Publish a
complete file atomically only after the exporting job has succeeded. Preserve
its original modification time through transfer; renewing timestamps on old
content defeats freshness checking. The default live-import age is 900
seconds. Includes and GENERATE directives are disabled. A trusted historical
reference uses the separate staging command above rather than repeatedly
pretending to be a fresh live import.

The packaged `deployment/Export-DnsZoneMonitor.ps1` is an optional native
exporter for Windows DNS. Run it locally on an authorized DNS server with the
DnsServer module and DNS export permissions. It checks the zone type and SOA
serial before/after export, normalizes the master file to UTF-8 and replaces
its output atomically. Create a private output directory beforehand, with an
ACL restricted to the service identity and administrators; the script does
not change ACLs.

For example, on the Windows DNS server:

```powershell
.\Export-DnsZoneMonitor.ps1 -Zone example.test -ExportId dns-a -OutputDirectory C:\DNSMonitorExports
```

Use an existing authenticated, encrypted file transport to deliver the
completed export to the site's private import directory. Schedule the exporter
and transport inside the live-import freshness limit. The script creates no
scheduled tasks, changes no DNS records and grants no permissions. Validate
the exporter on the target Windows Server version. Default-view exports do not
cover every Windows DNS policy/zone-scope view.

## Security and operational boundaries

All monitoring runs as the Checkmk site user. Rules can direct queries toward
internal DNS servers and select private site imports, so restrict rule editing
to trusted administrators. Public discovery and direct verification need
outbound standard DNS access: public discovery uses UDP with TCP fallback
for truncated replies, while direct baseline checks and AXFR use TCP.
Blocking that egress results in incomplete monitoring rather than a
provider-API fallback. Public discovery accepts only public unicast destinations,
follows bounded referrals, validates glue scope and resolves out-of-bailiwick
nameserver addresses through standard DNS. It checks every advertised parent
nameserver identity using a working address; it does not reach every anycast
instance or every parent IP from one network location. Standard DNS answers marked
authoritative are not a cryptographic trust boundary.

Persistent state is scoped to the Checkmk host and zone, schema-versioned,
site-owned and mode 0600 under a private 0700 directory. File locks serialize
polling and approval. Writes use atomic replacement and durable flushing;
stored approved/current snapshots are checked against their canonical hashes.
This protects against accidental inconsistency; a hash is not a defence
against an attacker who can rewrite the site user's state and hashes.

Complete snapshots are bounded to 20,000 records and 16 MiB. Per-zone state
is bounded to 96 MiB. Retained history contains up to 30 transitions/approvals
and is trimmed further when necessary for the size limit. Pending findings
are retained separately, with an 8 MiB detail bound for each query/census
evidence group and at most 64 census-source identities. Overflow preserves
change hashes, a visible status and bounded samples; it cannot conceal a
proven critical change. A state-write failure reports Collection CRIT while
preserving the DNS check results already obtained. Back up the private
directory for recovery and longer history. Aggregate special-agent output is
allocated at most 32 MiB per invocation and 20 MiB per zone line, including
combined approved-reference and candidate inventory. If inventory would exceed its zone's
share, the collector suppresses that inventory, reports the limit, and keeps
independent check statuses. Confirmed alarms are never replaced with an empty
successful zone. Oversized or corrupt data is never accepted
as a successful empty zone.

DNS values, including TXT contents, may contain sensitive information. Protect
Checkmk inventory, service details, state exports and backups. Never commit
production zone inventories, secrets or private DNS audit data to the public
repository.

## Failure analysis and incident use

Start with Baseline, Availability and Coverage:

- **No baseline:** review the automatically staged complete/partial candidate
  or stage a trusted export. Never approve an incident baseline from potentially
  changed DNS without independent verification.
- **AXFR refused or stale import:** independent direct checks continue. Inspect
  Coverage to see the known-RRset and unknown-name limitations.
- **Delegation discovery unavailable:** approved/pinned endpoints remain usable.
  Investigate DNS egress and parent responses; incomplete public delegation is
  not silently accepted as unchanged.
- **Observed drift followed by timeout:** the earlier finding remains until
  matching evidence or explicit reference approval resolves it.
- **Many query failures:** verify target IPs, DNS service availability and
  authoritative behavior. SERVFAIL/timeouts are not counted as deletions.
- **Incomplete coverage:** inspect exclusions, endpoint/query caps and budgets.
  Increase a bounded budget only when needed, or split zones over hosts.
- **Private-file/state failure:** inspect ownership, permissions, symlinks,
  JSON integrity and available storage as the site user.
- **Stale monitoring observation:** fix scheduling/collector duration. Fresh
  collection status must not be manufactured by renewing stored timestamps.

The current network viewpoint is the Checkmk site's DNS path. An additional
independent Checkmk site can run the same package and separately approved
reference to compare another viewpoint. This change does not deploy such an
instance. Anycast DNS, geographic answers, split views and deliberate traffic
steering require an appropriate reference per viewpoint. A legitimate dynamic
RRset will alert when its approved values change unless an intentional policy
suppresses it.

## Upgrade, removal and validation evidence

Existing state schema 1 and canonical zone/host identities remain usable.
Previously saved rules without a mode now use the external default; review
their target and baseline configuration before activating the upgrade.
Select `zone` explicitly when retaining the old complete-collection
workflow. Legacy payloads retain the five original service identities;
external mode adds Availability, Delegation, Coverage and Baseline. Rediscover
services after changing mode.

Keep private state and rule backups before upgrading. Rollback restores the
matching prior package/configuration and preserved state, not partial query
output. Remove the special-agent rules and discovered services before removing
the MKP. Revoke any transfer permissions and remove/securely archive site-side
imports, TSIG files and private state when no longer needed. If used, separately
remove Windows exporter schedules and transport jobs.

Focused synthetic tests exercise refused/truncated AXFR, local reference
approval, direct manipulations during source outages, preserved findings,
authoritative/negative-response rules, delegation logic, coverage accounting,
parser bounds, inventory provenance and Checkmk rule defaults. Actual current
CI and clean-site evidence belongs to the exact commit being installed.
Vendor-specific live Windows validation, incident behavior on a production
provider and distributed monitoring must be assessed in the target environment.
This implementation does not deploy or modify production DNS.

There is no full DNSSEC chain-validation engine, authenticated exhaustive
NSEC/NSEC3 enumeration, brute-force name discovery, provider-API client,
Windows DNS Audit Event Log ingestion or Agent Bakery deployment in this
package. Classical NSEC walking and optional public CT name hints are
best-effort discovery mechanisms, not completeness guarantees. These do not replace the required external
baseline checks. DNS cannot universally enumerate a public zone when transfer
is denied, and polling cannot recover every change reverted between polls.

## Protocol references

- [RFC 5936: DNS Zone Transfer Protocol (AXFR)](https://www.rfc-editor.org/rfc/rfc5936.html)
- [RFC 8482: Minimal-Sized Responses to DNS ANY Queries](https://www.rfc-editor.org/info/rfc8482/)
- [RFC 2181: Clarifications to the DNS Specification](https://www.rfc-editor.org/rfc/rfc2181.html)
- [RFC 4035: Protocol Modifications for DNSSEC](https://www.rfc-editor.org/rfc/rfc4035.html)
- [RFC 4470: Minimally Covering NSEC Records](https://www.rfc-editor.org/rfc/rfc4470.html)
- [IANA root-server identities and addresses](https://www.iana.org/domains/root/servers), pinned from the published set verified on 2026-12-08.

<!-- code-derived-reference:start -->
## Code-derived operational reference

This section is generated from the canonical manifest and current source tree. Edit the code or manifest first, then run `python3 tools/ci/generate_package_reference.py --write` from the repository root.

### Installation

- Canonical package: `dns_zone_monitor` version `1.2.0`; minimum Checkmk version `2.4.0p5`; maximum asserted version: 2.5.99.
- Canonical manifest: `dns_zone_monitor/src/info`; it declares 11 packaged files.
- Repository MKP artifacts present: `dns_zone_monitor-1.1.0.mkp`.
- Checksum files present: `dns_zone_monitor-1.1.0.mkp.sha256`.
- Source under `src/` is authoritative; generated MKP files and this reference must match it.

### Configuration and components

- **Agent-based checks:** `src/dns_zone_monitor/agent_based/dns_zone_monitor.py`.
- **Server-side calls:** `src/dns_zone_monitor/server_side_calls/special_agent.py`.
- **Rulesets:** `src/dns_zone_monitor/rulesets/special_agent.py`.
- **Executables:** `src/dns_zone_monitor/libexec/agent_dns_zone_monitor`, `src/dns_zone_monitor/libexec/dns_zone_core.py`, `src/dns_zone_monitor/libexec/dns_zone_delegation.py`, `src/dns_zone_monitor/libexec/dns_zone_discovery.py`, `src/dns_zone_monitor/libexec/dns_zone_external.py`, `src/dns_zone_monitor/libexec/dns_zone_probe.py`.
- **Check manuals:** `src/dns_zone_monitor/checkman/dns_zone_monitor`.
- **Other packaged source:** `src/dns_zone_monitor/deployment/Export-DnsZoneMonitor.ps1`.
- Registered special-agent names: `dns_zone_monitor`.
- Registered check plug-in names: `dns_zone_monitor`.

### Validation

- Package-specific tests: `tests/test_dns_zone_delegation.py`, `tests/test_dns_zone_discovery.py`, `tests/test_dns_zone_external.py`, `tests/test_dns_zone_external_wire.py`, `tests/test_dns_zone_monitor_check.py`, `tests/test_dns_zone_monitor_core.py`, `tests/test_dns_zone_probe.py`, `tests/test_dns_zone_rules.py`.
- Any behavior change must update or add focused tests before the generated documentation is refreshed.

### Security

- No Checkmk password or secret form was detected in the current package source.
- The source performs network or remote-system access. Keep timeouts bounded, validate responses, and prevent authenticated redirects or unintended environment-proxy use.

### Troubleshooting

- Emitted Checkmk sections detected in source: `dns_zone_monitor`.
- For special agents, inspect the generated command without exposing secrets, run it as the site user, and verify that every emitted section has a matching parser/check registration.
<!-- code-derived-reference:end -->
