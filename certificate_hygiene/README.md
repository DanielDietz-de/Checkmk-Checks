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
critical/warning findings, errors, scanned files, duration and report age.

| Observation | Default policy |
| --- | --- |
| Public certificate without a use/store match | Informational metadata; optional WARN |
| Unencrypted private key without declared use or exact approval | CRIT |
| Encrypted private key without declared use or exact approval | WARN |
| Private-key PFX/P12 readable with an empty password | CRIT until exact-file approval; Windows full bag coverage remains UNKNOWN |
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

Checkmk Setup has **Certificate file hygiene** under service monitoring
parameters. Configure narrow host conditions. `approved_files` requires:

- An exact absolute `path`, matching the collector output including case.
- A SHA-256 `sha256` of the **entire file**, not a certificate thumbprint.
- `owner`, `reason` and `expires` in YYYY-MM-DD format (inclusive UTC date).
- Optional `allow_ca_key` for the reviewed CA role and `allow_duplicate` for
  this particular copy. Both default to false.

No wildcard/directory approvals exist. Content replacement invalidates the
approval. Installed-store matches and declared service use do not approve
private-key containers. Approvals never suppress exposure, replaceability,
scan errors, weak certificate parameters or declared certificate validity.
Expired approvals remain a warning until reviewed or removed.

Windows PFX inspection is deliberately partial even on the modern runtime.
The bounded certificate loader does not prove that every orphaned or nested
key/secret bag was inventoried. The collector uses the actual private-key
object's public identity for correlation, and never treats a certificate-only
collection as proof of a public-only PFX. Every Windows PFX report therefore
retains `pfx_bag_inventory_unverified` (or a more specific inspection failure).
An exact approval can remove the container-assignment finding; it cannot turn
this coverage gap into OK. Confirmed critical findings still remain CRIT.
This limitation also applies to an intentionally retained IIS CCS PFX.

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
exception text in the protocol. The Checkmk server independently validates it.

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
sha256sum -c certificate_hygiene-1.0.0.mkp.sha256
mkp install certificate_hygiene-1.0.0.mkp
```

The MKP installs checks/rules/manuals and exposes host files below
`~/local/share/check_mk/agents/`. It does not itself push code to every server.
Use the normal managed agent deployment (configuration management/GPO) to
distribute the following host files. No Agent Bakery extension is included.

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

Copy both `mk_certificate_hygiene.ps1` and `mk_certificate_hygiene.cmd` to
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

## Discovery and fleet acceptance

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
the Windows agent timeout of 360 seconds is the required outer process
watchdog. A direct interactive invocation does not provide that external
watchdog. The protocol is capped at 4 MiB. Retained error/detail lists are capped, with totals still visible.

An exhausted limit or permission/enumeration error is a coverage failure,
never evidence of an empty host. Candidate parsing errors remain visible.
Known critical findings survive incomplete/stale valid reports.
Invalid JSON/schema is UNKNOWN without echoing untrusted data.
Negative structured results return exit code zero so that the agent caches
the failure report and does not run an expensive failing scan every minute.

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
versions/configuration through the same deployment process. Schema version 1
is explicit; unsupported versions are UNKNOWN. Service/rule names are stable.
Roll back the MKP and collectors together, retaining reviewed configuration
and prior monitoring evidence. There are no migration accounts or credentials.

To remove, first remove deployment assignments and asynchronous plugin
entries, then the host collector, optional Windows launcher, config and their plugin-specific
agent cache. In the site, remove certificate-hygiene rules/services and run
`mkp remove certificate_hygiene`. Do not delete the whole shared agent cache
or unrelated plugin configuration. Certificate/key files are never removed
by this package or by its removal procedure.

## Validation and sources

Focused Python tests cover schema and policy attacks, generated cryptographic
fixtures, ACL/mask behavior, scan limits and failure propagation.
Windows CI exercises Windows PowerShell 5.1 restricted-mode behavior and the
modern PowerShell runtime with generated material, including persistent
key-store side-effect checks. The normal repository pipeline builds
the MKP and runs the installed collector, parser and real Checkmk Result/rule
classes in both pinned Checkmk containers. No checked-in private-key fixtures
or substituted API classes are used for that site-runtime test.
CI evidence belongs to the reviewed commit; this does not assert a production
fleet rollout or live-host operating-system certification.

- [Checkmk plug-in APIs](https://docs.checkmk.com/plugin-api/latest/)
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

- Canonical package: `certificate_hygiene` version `1.0.0`; minimum Checkmk version `2.4.0p34`; maximum asserted version: 2.5.99.
- Canonical manifest: `certificate_hygiene/src/info`; it declares 9 packaged files.
- Repository MKP artifacts present: `certificate_hygiene-1.0.0.mkp`.
- Checksum files present: `certificate_hygiene-1.0.0.mkp.sha256`.
- Source under `src/` is authoritative; generated MKP files and this reference must match it.

### Configuration and components

- **Agent-based checks:** `src/certificate_hygiene/agent_based/certificate_hygiene.py`.
- **Rulesets:** `src/certificate_hygiene/rulesets/certificate_hygiene.py`.
- **Check manuals:** `src/certificate_hygiene/checkman/certificate_hygiene_findings`, `src/certificate_hygiene/checkman/certificate_hygiene_scan`.
- **Other packaged source:** `src/agents/config/certificate_hygiene.linux.json`, `src/agents/config/certificate_hygiene.windows.json`, `src/agents/plugins/mk_certificate_hygiene`, `src/agents/plugins/mk_certificate_hygiene.cmd`, `src/agents/plugins/mk_certificate_hygiene.ps1`.
- Registered check plug-in names: `certificate_hygiene_findings`, `certificate_hygiene_scan`.

### Validation

- Package-specific tests: `tests/test_certificate_hygiene_check.py`, `tests/test_certificate_hygiene_linux.py`, `tests/test_certificate_hygiene_rules.py`, `tests/test_certificate_hygiene_windows_collector.py`.
- Any behavior change must update or add focused tests before the generated documentation is refreshed.

### Security

- No Checkmk password or secret form was detected in the current package source.
- Static analysis did not identify a supported direct remote-network client. This is not proof of network isolation; review extensionless and non-Python executables before deployment.

### Troubleshooting

- Emitted Checkmk sections detected in source: `certificate_hygiene`.
- Verify deployment path, permissions, registration name, and the exact input/output contract represented by the source files above.
<!-- code-derived-reference:end -->
