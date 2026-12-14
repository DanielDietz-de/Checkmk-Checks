# Certificate File Hygiene

<!-- compatibility-badges:start -->
![Checkmk min](https://img.shields.io/badge/Checkmk%20min-2.4.0p34-2f4f4f) ![packaged](https://img.shields.io/badge/packaged-2.5.0p9-blue) ![usable until](https://img.shields.io/badge/usable%20until-2.5.99-green)
<!-- compatibility-badges:end -->

Read-only certificate and private-key file hygiene for **Linux and Windows**.
The package searches bounded local regular-file content and reports unnecessary
or exposed key material without importing, deleting, revoking or changing it.

A certificate is public data; a private key or an exported key container can
enable impersonation after a host compromise. A certificate present in a store
does not establish that an exported file is needed. Conversely, Linux services
and IIS Centralized Certificate Store can legitimately use certificate files.
This package keeps these facts separate.

## Services and policy

| Service | Purpose | Failure behavior |
| --- | --- | --- |
| Certificate file scan | Scope, freshness, limits and inspection errors | UNKNOWN for incomplete or invalid data; CRIT for stale/future reports |
| Certificate file security | Aggregate actionable file findings | Known CRIT survives stale/incomplete coverage; otherwise coverage gaps are UNKNOWN |

No per-file service explosion is created. Details identify paths and reason
codes, with critical findings first. Metrics count candidates, sensitive files,
active critical/warning findings, accepted findings, errors, scanned files, duration and report age.

| Observation | Default policy |
| --- | --- |
| Public certificate without a use/store match | Informational metadata; optional WARN |
| Unencrypted private key without declared use or exact approval | CRIT |
| Encrypted private key without declared use or exact approval | WARN |
| Private-key PFX/P12 readable with an empty password | CRIT until targeted approval; Windows full bag coverage remains unverified |
| PFX, JKS or another container whose contents cannot be established | Unresolved; WARN finding, UNKNOWN coverage when inspection failed |
| Sensitive file readable by an unapproved identity | CRIT |
| Candidate or ancestor permits unapproved modification/replacement | CRIT |
| Proven matching CA private key without explicit CA-role approval | CRIT |
| Duplicate private material at multiple scanned paths | WARN unless each intended copy is approved |
| Legacy certificate parameters associated with private/declared/approved material | WARN |
| Declared certificate expired/not yet valid, or expires within 7 days | CRIT |
| Declared certificate expires within 30 days | WARN |

A public intermediate/root in a chain does **not** make a leaf key a CA key.
Matching public-key fingerprints or an actual private-key association establish
the CA finding. Certificate expiry never removes the risk of a leaked key.
Public trust bundles alone do not trigger expiry alarms by default.

### Declared use and exceptions

Protected host JSON can list `known_used_files` with an exact `path` and
`purpose`. This is an operator declaration, not automatic analysis of active
service bindings. Declare both the key and its separate certificate if both
are required; certificate validity is evaluated on declared certificate files.

Version 1.1 accepts **individual finding codes** through the **Agent Bakery**.
In **Certificate file hygiene collector (Linux, Windows)**, open the relevant
**Linux** or **Windows** settings and enable **Accepted findings for exact files**.
Use narrow host conditions. Each entry requires all six fields:

| Field | Required value |
| --- | --- |
| `path` | Exact absolute collector file path, no wildcard or directory approval. Linux is case-sensitive. Windows ignores ASCII letter case only; preserve non-ASCII characters exactly. |
| `sha256` | SHA-256 of the **entire file**, 64 hexadecimal characters. A certificate thumbprint or public-key fingerprint is not interchangeable. |
| `finding_codes` | One or more explicitly selected codes from the table below. No code is accepted implicitly. |
| `owner` | Responsible team or role, at most 512 characters. |
| `reason` | Specific false-positive explanation or approved business need, at most 512 characters. |
| `expires` | Valid calendar date `YYYY-MM-DD`; valid through that UTC day's end. Expiry is evaluated using Checkmk server time. |

**Example workflow:**

1. Open **Certificate file security** and inspect the path, finding code and
   whole-file SHA-256 in the details. Confirm the file and its intended use.
   If the report has no whole-file hash, resolve the read/size/change problem
   first; a partial or unavailable file cannot receive a content-bound acceptance.
2. Add one entry under the appropriate OS in the host-conditioned Bakery rule.
   Select only the specific codes to accept. For example, a required restricted
   private key may need `unassigned_private_key`; that selection does **not**
   accept `key_exposure`, `file_replaceable`, a CA key or a duplicate copy.
3. Set the owner, reason and expiry, then bake and distribute the updated agent
   configuration through the existing deployment process.
4. Allow the next asynchronous collector execution and agent fetch. Verify
   **ACCEPTED; original CRIT/WARN**, owner, reason, expiry and source in the service
   details. Accepted findings do not contribute to active WARN/CRIT counts.
5. To revoke, remove the entry, re-bake/redeploy and obtain a fresh collector
   report. A previously cached report retains its declarations until refreshed
   or expired; removing a Bakery rule alone does not rewrite an agent cache.

Manual deployment uses the same protected JSON contract. This is a structural
example; replace the synthetic hash with the exact current whole-file hash:

```json
{
  "approved_files": [
    {
      "path": "/srv/application/tls/server.key",
      "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "finding_codes": ["unassigned_private_key"],
      "owner": "Application operations",
      "reason": "Required TLS private key for the documented application",
      "expires": "2027-03-31"
    }
  ]
}
```

All original file facts remain in the report. The collector does not remove
accepted files, skip their inspection or assign a monitoring severity. The
Checkmk server validates and matches the declarations. A changed file hash,
another path or another finding code does not match the acceptance. Identical
matches from an index and the filesystem count once; the same material at a
different path needs its own review. Expired declarations remain WARN until
reviewed or removed, and the original findings become active again.

| Finding code | Specific observation accepted |
| --- | --- |
| `unassigned_private_key` | Private key accessible without a supplied password, with no declared use |
| `private_key_protection_unknown` | Unassigned private key whose protection is unknown |
| `unassigned_encrypted_key` | Encrypted private key with no declared use |
| `unapproved_key_container` | Private-key container accessible without a supplied password |
| `container_unknown` | Container contents/protection unresolved |
| `unparsed_candidate` | Certificate-like file not reliably identified |
| `unassigned_public_certificate` | Public certificate without a use/store match when that policy is enabled |
| `key_exposure` | Sensitive file accessible to an unapproved identity |
| `file_replaceable` | File or parent permits unapproved modification/replacement |
| `permissions_unknown` | This file's permission assessment unresolved |
| `inspection_failed` | This file's inspection finding; independent scan failures remain active |
| `ca_private_key` | Matching CA private key requiring an approved role |
| `duplicate_key_material` | This particular duplicate copy |
| `weak_certificate_crypto` | Legacy key/signature parameters in this file |
| `certificate_not_yet_valid` | Declared certificate not yet valid |
| `certificate_expired` | Declared certificate expired |
| `certificate_expiry` | Declared certificate approaching expiry |

A fully hashed false positive may explicitly accept its own identified content
assessment and permission uncertainty. Both corresponding codes must be selected
when both exist. The scan service reports accepted file assessments separately
and retains raw error counters. This is an accepted inspection gap, not evidence
that the parser verified the contents. Only recognized stable file-assessment
codes qualify. Unknown failures, timeouts, parser/resource bounds, inaccessible
paths, missing/truncated error records, stale reports and scan-wide failures
remain active. No wildcard, blanket host or directory acceptance is available.
The 1,000-entry limit is additionally constrained by the complete 64-KiB config
limit; long paths or explanations can reach the byte limit sooner.

Accepting `key_exposure` or `file_replaceable` is an explicit risk acceptance for
that finding at that exact path/hash. File hashing does not bind ACL contents;
it does not certify access controls or automatically expire merely because ACLs
change. Review such exceptions particularly narrowly and use a finite expiry.

The central **Certificate file hygiene** service-parameter rule offers the same
optional **Accept only selected finding codes** field. Existing 1.0 entries
without `finding_codes` retain legacy behavior: assignment/container findings,
and optional `allow_ca_key` / `allow_duplicate`, are permitted, while exposure,
replacement, inspection, weak crypto and certificate validity remain active.
When `finding_codes` is selected, legacy switches do not add implicit permission.
Equivalent central and baked targeted matches count once, with central audit
text preferred. No host-provided `approved=true` or severity flag is honored.

Bakery declarations travel through protected root/administrator-controlled host
configuration, like declared file use. They are operator policy, not signed
attestation by the Checkmk server. A root/SYSTEM compromise can already falsify
all agent observations. Keep both agent configuration and transport protected.

Windows PFX inspection is partial even on the modern runtime. The bounded
certificate loader does not establish that every orphaned or nested key/secret
bag was inventoried. Every Windows PFX retains `pfx_bag_inventory_unverified`
(or a more specific failure). A legacy assignment approval alone leaves this
UNKNOWN. A targeted acceptance may explicitly include `inspection_failed` for
this stable, fully hashed per-file limitation, alongside the actual container
and other findings. The service then records the accepted limitation; it never
claims a complete bag inventory or proves strong password protection.

Other parameters: `max_age=93600` seconds (26 hours),
`minimum_rsa_bits=2048`, `expiry_warning_days=30`,
`expiry_critical_days=7`, `warn_unassigned_public=false`,
`max_details=40`. Critical expiry must not exceed warning expiry.
An invalid policy disables approvals and reports UNKNOWN unless a confirmed
critical finding remains. A changed collector timestamp more than five
minutes into the future is a critical scan failure.

## Architecture and compatibility

The monitored-host collector produces one ASCII-escaped JSON line in
`<<<certificate_hygiene:sep(0)>>>`. Only bounded public metadata is sent:
paths, file hashes, public-key fingerprints, certificate validity/algorithms,
permission classifications, declarations and fixed error codes.
There are no certificate subjects, raw ACL dumps, private bytes, passwords or
raw exception messages in the protocol. Approval owner/reason text is operator
metadata: do not put credentials or secret content in these fields. The Checkmk server independently validates it.

- Checkmk agent-based API v2 and rulesets API v1. The repository runtime matrix
  installs and exercises the package on **2.4.0p34 and 2.5.0p9**; other patches
  within the declared range are not separately certified.
- Linux: Python 3.9+ and OpenSSL 3.0+ at `/usr/bin/openssl`; a POSIX local filesystem
  with usable file descriptors and POSIX ACL xattr semantics. Use root for
  intended whole-host coverage. The collector has no third-party Python dependency.
- Windows recommended deployment: PowerShell 7.5+ with .NET 9+ and a Checkmk
  agent running as SYSTEM or an explicitly qualified privileged account.
  Bounded partial PFX inspection requires the public X509CertificateLoader API with
  explicit Pkcs12LoaderLimits and EphemeralKeySet. Windows PowerShell 5.1 with
  a fully patched .NET Framework 4.7.2+ supports restricted PEM/DER, file/ACL
  and store inspection; PFX inspection there reports UNKNOWN with
  pfx_bounded_import_unavailable. No unbounded legacy or persistent import
  fallback is used.
- The package does not scan network devices, macOS, inaccessible VM images or
  other hosts remotely. Install the matching collector on each intended server.

The host and its agent remain a trust boundary: a fully compromised root or
SYSTEM account can falsify agent data. Use the existing authenticated/encrypted
Checkmk agent transport and protect monitoring configuration separately.
Collectors make no network requests and use no credentials.

## Installation

### Checkmk server — site user

Obtain the versioned MKP and checksum from the repository release pipeline.
Verify the downloaded checksum file before installation:

```bash
sha256sum -c certificate_hygiene-1.1.0.mkp.sha256
mkp add certificate_hygiene-1.1.0.mkp
mkp enable certificate_hygiene 1.1.0
```

The MKP installs checks/rules/manuals and exposes host files below
`~/local/share/check_mk/agents/`. It does not itself push code to every server.
Version 1.1 includes an Agent Bakery plug-in and an agent configuration rule.
Use the Bakery on a commercial Checkmk edition, or the documented manual/configuration
management deployment on editions without it. The Bakery API and artifact generation
are validated on the same 2.4/2.5 runtime matrix; the open-source CI images do not
provide a commercial MSI/RPM/DEB baking service.

### Agent Bakery — Checkmk Setup

Install the 1.1 MKP **before** distributing 1.1 collectors. Under **Setup > Agents >
Windows, Linux, Solaris, AIX**, add the rule **Certificate file hygiene collector
(Linux, Windows)** (`certificate_hygiene`). Restrict its host conditions to the
intended server roles. The separate **Certificate file hygiene** service-parameter
rule continues to control thresholds, freshness and optional central approvals.
The Bakery rule also manages targeted per-file acceptances under each OS.

1. Enable the collector and choose `standard` or `large`.
2. Review Linux and Windows roots, exclusions, known uses and trusted identities.
   Omitted roots use the default local scope. An explicit list replaces it.
3. Set optional budget overrides and the scan interval. Enable filename-index hints
   only when desired; this does not enable or install an operating-system index.
4. Add any reviewed **Accepted findings for exact files** entries under Linux or
   Windows, using the procedure above. Empty lists accept nothing.
5. Bake the agent packages and distribute them through the existing Agent Updater
   or managed deployment. Check the effective roots and budgets in the scan service.
6. Configure the periodic service-discovery rule described below, so new services
   are added automatically after the first collector report arrives.

| Profile | Scan budget | Read budget | File budget | Candidate records |
| --- | ---: | ---: | ---: | ---: |
| `standard` | 300 seconds | 1 GiB | 500,000 | 1,000 |
| `large` | 1,800 seconds | 8 GiB | 2,000,000 | 5,000 |

Profiles are explicit host rules, not guesses based on RAM, CPU or disk capacity.
Both default to a daily asynchronous interval of 86,400 seconds. Optional numeric
`budgets` overrides replace individual profile values. The Windows watchdog is
always `max_seconds + 60` seconds; the interval must exceed that watchdog. Set the
central `max_age` above the interval plus expected scan duration and scheduling
delay. The default 26-hour freshness policy is appropriate for the standard and
large daily profiles; review it for custom two-hour scans.

The Bakery emits plain protected-config JSON without a comment header, the Linux
interval plug-in, and one Windows CMD plug-in. The Windows PowerShell payload is
installed in the agent `bin` directory. A narrow `run: false` entry prevents a
leftover 1.0 PowerShell plug-in from executing a second time. No unrelated agent
execution entries are replaced. Scope and trust validation reject invalid rules
instead of broadening the search.

### Linux monitored host — root

Stage the supplied Linux script and configuration in a protected deployment
directory, then install them. `/secure-staging` below is the operator's staging
directory, not a package-created path.

```bash
install -d -m 0755 /usr/lib/check_mk_agent/plugins/86400
install -d -m 0755 /etc/check_mk
install -o root -g root -m 0755 /secure-staging/mk_certificate_hygiene \
  /usr/lib/check_mk_agent/plugins/86400/mk_certificate_hygiene
install -o root -g root -m 0600 /secure-staging/certificate_hygiene.linux.json \
  /etc/check_mk/certificate_hygiene.json
```

The interval directory requests the agent's daily asynchronous cache.
The observation timestamp remains the original scan time. Do not execute a
filesystem scan synchronously on every minute's Checkmk request.

Linux config defaults to supported local filesystems below `/`; pseudo,
automount, remote, FUSE and unknown filesystem types are excluded and reported.
ZFS/NTFS/NTFS3 content is examined, but their different possible ACL models
are reported as unknown permissions. Explicit
`roots` may instead be a nonempty array of absolute paths.
Symlinks are not followed. Inspect the reported scope/exclusions before
accepting coverage, particularly on container hosts and bind mounts.

```json
{
  "roots": "auto",
  "excluded_paths": ["/proc", "/sys", "/dev"],
  "allowed_group_ids": [0],
  "known_used_files": [
    {"path": "/etc/example/tls/server.key", "purpose": "Example HTTPS listener"},
    {"path": "/etc/example/tls/server.crt", "purpose": "Example HTTPS listener"}
  ],
  "max_seconds": 300,
  "max_files": 500000,
  "max_candidates": 1000,
  "max_file_size": 2097152,
  "content_scan_bytes": 65536,
  "max_read_bytes": 1073741824
}
```

Only add a service group to `allowed_group_ids` after reviewing its members.
The configuration and ancestor directories must be owner controlled.
A writable configuration is rejected, not silently trusted. Read permissions
are evaluated using POSIX mode and effective POSIX ACL masks; replacement
risk includes ancestor directories.

### Windows monitored host — administrator

The packaged Windows source files are below
`~/local/share/check_mk/agents/windows/plugins/` on the Checkmk site.
For manual deployment, copy both `mk_certificate_hygiene.ps1` and `mk_certificate_hygiene.cmd` to
`C:\ProgramData\checkmk\agent\plugins\` and the supplied
`certificate_hygiene.windows.json` to
`C:\ProgramData\checkmk\agent\config\`.
Protect both the config and its directory from nonadministrative writes.
The configuration parser checks this boundary; do not make a blanket
recursive ACL change to the whole Checkmk agent directory.

Install the supported PowerShell 7 runtime through your normal software
deployment. The supplied CMD launcher selects the fixed PowerShell 7 install
path (including the 32-bit agent case); it does not search PATH or change the
execution policy. A missing runtime produces a failed section, not an empty
clean scan.

Merge these entries into the existing agent `check_mk.user.yml` plugin execution
configuration; preserve the host's other plugin entries. Disable direct PS1
execution to avoid duplicate sections or accidental legacy execution:

```yaml
plugins:
  execution:
    - pattern: mk_certificate_hygiene.ps1
      run: no
    - pattern: mk_certificate_hygiene.cmd
      async: yes
      timeout: 360
      cache_age: 86400
```

Windows `roots=null` discovers fixed local drive roots. An explicit nonempty
array can define a managed scope. Default `excluded_paths=[]`.
UNC paths, reparse points and directory-mounted volumes without drive letters
are not silently traversed; unresolved coverage is reported. The
`known_used_files` shape and resource settings are the same as Linux.
Use JSON-escaped backslashes in Windows paths.

`trusted_sids` defaults to SYSTEM (`S-1-5-18`), local Administrators
(`S-1-5-32-544`) and the fixed Windows TrustedInstaller service SID.
The latter is part of the operating-system trust boundary; it is not a blanket
allowance for all services. Config-file integrity uses this fixed set, not
the configurable scan allowlist. Add only reviewed service identities. DACL evaluation is
conservative: unapproved allow entries and ancestor write permissions are
reported; it is not a full AD group/token/effective-access simulation.
Deny entries do not cancel suspicious allow entries in this assessment.

Public fingerprints are compared with readable **LocalMachine** stores.
Current-user and unloaded service-user stores are outside that comparison.
Store membership is informational. Bounded partial empty-password PFX inspection on the modern runtime is ephemeral;
a failed probe means unknown contents/protection, not proven strong encryption.
No passwords are guessed or accepted in configuration. Full Windows PFX
bag coverage remains explicitly unverified after a successful metadata probe.

## Host configuration reference

Linux reads `/etc/check_mk/certificate_hygiene.json`; Windows reads
`%ProgramData%\checkmk\agent\config\certificate_hygiene.windows.json`.
The Bakery writes these JSON files. Manual deployments use the supplied examples.
Do not overwrite a managed configuration by hand: change its Bakery rule instead.

| Field | Default | Accepted values and meaning |
| --- | --- | --- |
| `roots` | Linux `"auto"`; Windows `null` | A nonempty array of 1–64 absolute local directories replaces automatic scope. Windows accepts fixed local drive paths, not UNC/device paths. |
| `excluded_paths` | Linux `/proc`, `/sys`, `/dev`; Windows empty | Literal exact path/subtree exclusions, not globs; at most 256 Linux or 128 Windows entries. Linux matching is case-sensitive, Windows case-insensitive. |
| `known_used_files` | Empty | At most 1,000 exact `{path, purpose}` declarations. They do not expand search scope, prove live service use, or approve private containers. |
| `approved_files` | Empty | At most 1,000 targeted `{path, sha256, finding_codes, owner, reason, expires}` declarations; whole config still at most 64 KiB. Server-side matching, no collector suppression. |
| `allowed_group_ids` | Linux `[0]` | At most 64 explicitly reviewed numeric group IDs used for permission assessment. |
| `trusted_sids` | Windows SYSTEM, Administrators, TrustedInstaller | At most 64 reviewed SIDs; broad Everyone/Users/Guests identities are rejected. Fixed trusted system identities remain included. |
| `max_seconds` | 300 | Integer 1–7,200; cooperative collector budget, not a guarantee against blocked native I/O. |
| `max_files` | 500,000 | Integer 1–10,000,000; also bounds directory enumeration. |
| `max_candidates` | 1,000 | Integer 1–5,000; the independent 4-MiB report and certificate-count limits still apply. |
| `max_read_bytes` | 1,073,741,824 | Integer 1,024–68,719,476,736 (64 GiB); includes content reads from both search sources. |
| `max_file_size` | 2,097,152 | Minimum 1,024; maximum 8 MiB Linux or 2 MiB Windows. Larger candidates remain unresolved. |
| `content_scan_bytes` | 65,536 | Minimum 1,024; maximum 1 MiB Linux or 64 KiB Windows; cannot exceed `max_file_size`. |
| `use_index_hints` | `false` | Boolean. Add available local filename-index candidates to the filesystem search, never replace it. |

The Bakery rule uses `enabled`, `profile`, `interval`, `budgets`, `use_index_hints`
and the `linux`/`windows` dictionaries. Its `use_index_hints` choice is emitted into
both host JSON files; the remaining Bakery structure is not a host JSON field. `interval` is 60–86,400 seconds and must
exceed the derived watchdog. `budgets` holds the four shared resource limits.
Per-OS dictionaries hold scope, declared use, targeted approvals, trust and parser-size limits.
Omitted fields use defaults; unknown or malformed settings fail validation.

Both collectors reject a missing explicitly selected config. The Windows launcher
always selects its managed config explicitly, preventing a misspelled or absent
baked config from silently expanding to all drives. Direct invocation without an
explicit config argument retains default-config behavior for backward compatibility.
A listed but missing scan root is a coverage error. Always verify the **reported**
roots, exclusions and effective budgets after installation.

## Independent search sources and file protection

The full filesystem walk and optional filename index are independent sources.
Their verified findings are combined as a union: a result need not appear in both.
Each retained file reports `discovery_sources` as `filesystem`, `index`, or both.
The same normalized path produces one record. Same key material at different
paths remains multiple records and can trigger the duplicate-key policy.

Index results are only untrusted path hints. Each path must still be in the local
configured scope, outside exclusions, and opened using the collector's normal
no-link/no-reparse and current permission checks. Deleted entries are not proof of
existing files; a stale, empty or unavailable index does not establish clean coverage.
If a file changes between the two observations, its approval digest is invalidated
and confirmed risk is retained with a change error rather than emitting duplicate
records or silently discarding an earlier positive finding.

Linux uses an existing trusted `/usr/bin/plocate` or `/usr/bin/locate`; Windows uses
an existing local Windows Search `SystemIndex` provider. Queries return at most 2,048 paths. Linux enforces a five-second subprocess
limit; Windows uses five-second connection/command limits plus elapsed-time checks. No `updatedb`, index rebuild, service
enablement or software installation is performed. Linux can overlap the query with
filesystem work; Windows performs the bounded COM query before traversal to avoid
unsafe cross-thread COM lifetime handling. This scheduling difference does not change
the union or deduplication semantics. Provider absence/failure is informational when
the fallback filesystem scan completes. The index never makes an incomplete walk OK.
Native Windows provider calls remain subject to the external agent watchdog.

The security service explicitly distinguishes:

| Observed material | Meaning |
| --- | --- |
| Certificate-only | Public certificate material with no private key identified **in this file**. This says nothing about a separate key elsewhere. |
| Key accessible without a supplied password | A plaintext key, or a supported container/key that opens with an empty password. |
| Encrypted key | A recognized encryption envelope. This does not certify password strength or nonempty-password protection. |
| Private key, protection unknown | Private-key evidence survives, but malformed/unsupported material prevents establishing protection. |
| Unresolved candidate/container | Contents and protection cannot be established reliably. |

Malformed private-key envelopes alongside valid public certificates cannot downgrade
a file to certificate-only. Linux probes supported encrypted PEM/DER keys with an
empty password using bounded OpenSSL public-output operations. Windows does not run
unbounded bare-key KDF imports; its recognized encrypted PEM/DER envelopes do not
prove that an empty password would fail. Windows PFX probing retains its bounded
loader and full-bag-inventory limitation. No passwords are collected or guessed.
The protocol contains no decrypted private material.

## Discovery and fleet acceptance

Both registered check plug-ins automatically discover one aggregate service as
soon as the `certificate_hygiene` section arrives: **Certificate file scan** and
**Certificate file security**. Empty successful scans and structured collection
failures also discover both services. No file-by-file service rules are required.
A host that has never sent the section cannot be discovered by this plug-in.

For unattended inclusion, configure **Setup > Services > Discovery rules > Periodic
service discovery** for the same host group. Enable automatic service configuration
updates that **add new services**, restricting the service selection to
`^Certificate file (scan|security)$` where the edition offers a service filter.
Keep vanished-service monitoring and do not automatically remove these security
services. For automatic inclusion in active monitoring, use the site's established
activation process or configure **Automatically activate changes** within its approved
activation window: Checkmk can activate all pending changes, not just this plug-in's.
The MKP and Bakery do not silently alter global discovery or activation policy.
The clean-site runtime tests exercise actual `cmk -I` discovery against cached
valid-empty and invalid reports, in addition to the API unit tests.

On one controlled host of each OS/role, run the installed collector directly:

```bash
# Linux host, root
/usr/lib/check_mk_agent/plugins/86400/mk_certificate_hygiene \
  --config /etc/check_mk/certificate_hygiene.json
```

```powershell
# Windows host, administrator
& "$env:ProgramFiles\PowerShell\7\pwsh.exe" -NoLogo -NoProfile -NonInteractive `
  -File "$env:ProgramData\checkmk\agent\plugins\mk_certificate_hygiene.ps1" `
  -ConfigPath "$env:ProgramData\checkmk\agent\config\certificate_hygiene.windows.json"
```

The output must contain exactly the named section and one JSON report.
Treat paths and public metadata as internal operational information; do not
paste full fleet output into public issues. Never use private key contents as
diagnostic input.

In Checkmk, discover the two services and activate changes. For **all servers**,
compare the deployment target inventory against hosts with both services,
a fresh report and accepted scope; a server without a deployed collector is
not covered by another host's successful scan. Enable regular service discovery
and missing-service monitoring, so removal of a previously discovered section
does not quietly remove coverage.

Roll out in host-role batches. Establish justified file-use declarations first,
then investigate exported/unused keys. Check ordinary server, CA, IIS CCS,
container and backup roles separately. Review scan errors/limits before raising
bounds; do not mass-exclude certificate directories or mass-approve findings.

## Bounds, errors and limitations

Default bounds are 300 seconds, 500,000 visited files, 1,000 candidate records,
2 MiB per candidate, 64 KiB content sniff per regular file, and 1 GiB total
file reads. All regular files receive bounded content inspection regardless
of suffix; recognized certificate/key suffixes receive deeper inspection.
PEM, DER and common key/container formats are classified conservatively.
Linux OpenSSL subprocesses have individual timeouts and bounded output;
Windows native imports have bounded input and explicit PFX work/certificate
limits. The scan clock is cooperative across filesystem/native operations;
the Windows agent timeout is the required outer process watchdog: 360 seconds
for the standard profile, otherwise the Bakery derives `max_seconds + 60`. A direct interactive invocation does not provide that external
watchdog. The protocol is capped at 4 MiB. Raising time/read budgets does not remove
candidate, certificate-metadata or transport limits. Retained error/detail lists are capped, with totals still visible.

An exhausted limit or permission/enumeration error is a coverage failure,
never evidence of an empty host. Candidate parsing errors remain visible.
Known critical findings survive incomplete/stale valid reports.
Invalid JSON/schema is UNKNOWN without echoing untrusted data.
Negative structured results return exit code zero so that the agent caches
the failure report and does not run an expensive failing scan every minute.

Each run starts a new scan. There is no persistent cursor, content cache or promise
that repeated incomplete runs eventually cover the whole server. At a 64-KiB
prefix, 1 GiB covers at most 16,384 such prefix reads before candidate reads are
counted. Review read volume, effective budgets and coverage errors on large hosts;
a larger file-count setting alone does not increase actual coverage. No folders
are mass-excluded to make a bounded scan appear complete.

Coverage is finite and explicit:

- No recursive archive/backup extraction, offline disk/image inspection,
  alternate data streams, network shares or arbitrarily embedded key search.
- Content hidden after the configured sniff window in an otherwise unrelated
  file can be missed. Files larger than the candidate bound remain unresolved.
- Linux does not infer active nginx/Apache/process bindings or import stores.
  Windows does not infer IIS/service binding use from mere store membership.
- Encryption/password strength, revocation, compromise history, HSM key
  protection and remote certificate presentation are not verified. CA roles
  require matching certificate evidence; a standalone key cannot reveal its
  issued-certificate role. Encrypted material without a usable public identity
  also limits CA/duplicate correlation. Duplicate detection is per host, not
  a cross-host key inventory.
- A permitted scope exclusion or skip is visible but is not scanned. Symlink
  targets must be reached through an included real path.
- Files created and removed between scans may be missed. This is periodic
  hygiene monitoring, not real-time endpoint detection.
- The package reports metadata and suggested triage, not an automatic deletion
  policy. Preserve evidence and follow the incident process for suspect keys.

A legitimate PFX for IIS CCS should receive a narrow content-bound approval.
An intended CA key requires an explicit CA-role approval. Encrypted backup
copies still need purpose, access control, retention and review.
Do not rotate or delete a file solely because its certificate is expired;
identify its consumer and respond to actual key exposure separately.

## Troubleshooting, upgrade and removal

For UNKNOWN, start with **Certificate file scan**: scope, fixed error codes,
elapsed time and counters. Check collector permissions, protected JSON,
local OpenSSL/framework availability, inaccessible volumes and resource
limits. Re-run only the affected scope in a controlled diagnostic window.
For stale data, check asynchronous execution/cache settings and host clock.
Clearing a cache does not approve files. Notification acknowledgement does
not change security policy.

Upgrade using the repository-built MKP and distribute matching collector
versions/configuration through the same deployment process. For 1.0 to 1.1, update
the server first: 1.1 can accept up to 5,000 candidate records and optional source/
budget and targeted-approval metadata, while still accepting 1.0 reports. Service names, policy rule IDs
and schema version 1 remain stable. Re-bake/redeploy 1.1 agents, ensure the Windows
JSON exists before enabling the explicit launcher, and remove old manual collector
copies only after verifying the managed deployment. The packaged Windows files
moved to `agents/windows/plugins`; manual host plug-in paths remain supported. Schema version 1
is explicit; unsupported versions are UNKNOWN. Service/rule names are stable.
Roll back the MKP and collectors together, retaining reviewed configuration
and prior monitoring evidence. There are no migration accounts or credentials.

To remove, first remove deployment assignments and asynchronous plugin
entries, then the host collector, optional Windows launcher, config and their plugin-specific
agent cache. In the site, remove certificate-hygiene rules/services and run
`mkp disable certificate_hygiene 1.1.0` followed by
`mkp remove certificate_hygiene 1.1.0`. Do not delete the whole shared agent cache
or unrelated plugin configuration. Certificate/key files are never removed
by this package or by its removal procedure.

## Validation and sources

Focused Python tests cover schema and policy attacks, generated cryptographic
fixtures, ACL/mask behavior, scan limits and failure propagation.
Windows CI exercises Windows PowerShell 5.1 restricted-mode behavior and the
modern PowerShell runtime with generated material, including persistent
key-store side-effect checks. The normal repository pipeline builds
the MKP and runs the installed collector, parser and real Checkmk Result/rule
classes in both pinned Checkmk containers. The runtime test also sends a targeted approval through the actual collector and
check, then changes the file and requires CRIT to return. No checked-in private-key
fixtures or substituted API classes are used for that site-runtime test.
CI evidence belongs to the reviewed commit; this does not assert a production
fleet rollout or live-host operating-system certification.

- [Checkmk plug-in APIs](https://docs.checkmk.com/plugin-api/latest/)
- [Checkmk Agent Bakery API](https://docs.checkmk.com/latest/en/bakery_api.html)
- [Microsoft Windows Search SQL examples](https://learn.microsoft.com/en-us/windows/win32/search/using-sql-and-aqs-to-query-the-index)
- [Checkmk Windows agent configuration](https://docs.checkmk.com/latest/en/agent_windows.html)
- [Checkmk Linux agent](https://docs.checkmk.com/latest/en/agent_linux.html)
- [Microsoft bounded PKCS12 loading](https://learn.microsoft.com/en-us/dotnet/api/system.security.cryptography.x509certificates.pkcs12loaderlimits)
- [Microsoft legacy certificate-import resource risk](https://support.microsoft.com/en-us/servicing/dotnetframework/2023/03/kb5025823-change-in-how-net-applications-import-x-509-certificates)
- [Microsoft X509KeyStorageFlags / EphemeralKeySet](https://learn.microsoft.com/en-us/dotnet/api/system.security.cryptography.x509certificates.x509keystorageflags)
- [IIS certificate binding and Centralized Certificate Store](https://learn.microsoft.com/en-us/iis/configuration/system.applicationhost/sites/site/bindings/binding)
- [NGINX SSL file configuration](https://nginx.org/en/docs/http/ngx_http_ssl_module.html)

<!-- code-derived-reference:start -->
## Code-derived operational reference

This section is generated from the canonical manifest and current source tree. Edit the code or manifest first, then run `python3 tools/ci/generate_package_reference.py --write` from the repository root.

### Installation

- Canonical package: `certificate_hygiene` version `1.1.0`; minimum Checkmk version `2.4.0p34`; maximum asserted version: 2.5.99.
- Canonical manifest: `certificate_hygiene/src/info`; it declares 11 packaged files.
- Repository MKP artifacts present: `certificate_hygiene-1.0.0.mkp`.
- Checksum files present: `certificate_hygiene-1.0.0.mkp.sha256`.
- Source under `src/` is authoritative; generated MKP files and this reference must match it.

### Configuration and components

- **Agent-based checks:** `src/certificate_hygiene/agent_based/certificate_hygiene.py`.
- **Rulesets:** `src/certificate_hygiene/rulesets/bakery.py`, `src/certificate_hygiene/rulesets/certificate_hygiene.py`.
- **Bakery:** `src/lib/python3/cmk/base/cee/plugins/bakery/certificate_hygiene.py`.
- **Check manuals:** `src/certificate_hygiene/checkman/certificate_hygiene_findings`, `src/certificate_hygiene/checkman/certificate_hygiene_scan`.
- **Other packaged source:** `src/agents/config/certificate_hygiene.linux.json`, `src/agents/config/certificate_hygiene.windows.json`, `src/agents/plugins/mk_certificate_hygiene`, `src/agents/windows/plugins/mk_certificate_hygiene.cmd`, `src/agents/windows/plugins/mk_certificate_hygiene.ps1`.
- Registered check plug-in names: `certificate_hygiene_findings`, `certificate_hygiene_scan`.

### Validation

- Package-specific tests: `tests/test_certificate_hygiene_bakery.py`, `tests/test_certificate_hygiene_check.py`, `tests/test_certificate_hygiene_linux.py`, `tests/test_certificate_hygiene_rules.py`, `tests/test_certificate_hygiene_windows_collector.py`.
- Any behavior change must update or add focused tests before the generated documentation is refreshed.

### Security

- No Checkmk password or secret form was detected in the current package source.
- Static analysis did not identify a supported direct remote-network client. This is not proof of network isolation; review extensionless and non-Python executables before deployment.

### Troubleshooting

- Emitted Checkmk sections detected in source: `certificate_hygiene`.
- Verify deployment path, permissions, registration name, and the exact input/output contract represented by the source files above.
<!-- code-derived-reference:end -->
