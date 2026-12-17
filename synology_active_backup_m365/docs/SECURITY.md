# Security

## Trust model

The Checkmk integration retrieves monitoring data from the token-protected API of the independently installed Synology collector. Neither the Checkmk special agent nor this repository writes to Synology Active Backup databases.

## API transport

The upstream collector exposes HTTP on TCP/9876 by default. HTTP protects neither the Bearer token nor the returned monitoring data against interception.

Use verified HTTPS by default. Terminate TLS at a trusted reverse proxy on the same NAS, restrict ingress to the site, and isolate port 9876. Allow GET /api/v1/status only during normal operation. Never publish the DSM configuration API. Keep names redacted and rotate any credentials used in earlier plain HTTP tests.

The executable uses system trust plus an optional absolute path to a site-readable PEM CA file. Certificate and hostname verification cannot be disabled. Configure the certificate DNS name. An explicit protected HTTP option is for an independently encrypted tunnel only. Network filtering by itself is insufficient. The tunnel and CA options are mutually exclusive.

## API token handling in Checkmk

The package targets Checkmk 2.5 for secure Password Store integration.

The Setup rule uses the `Password` form specification. The server-side-call plug-in passes a Password Store **reference** with `--token-id`; it does not expand the secret into the generated command line. The special agent resolves that reference at runtime through `cmk.password_store.v1_unstable`.

For direct manual execution only, the special agent also supports the explicit `--token` option provided by the same Checkmk password-store helper. Avoid using explicit tokens in shell history.

The special agent must never:

- print the token;
- include the token in errors;
- store the token in fixtures or cache files;
- send the token through an environment-configured HTTP proxy;
- follow an authenticated HTTP redirect to another origin.

The special-agent implementation therefore disables environment proxy inheritance and rejects redirects.

## Data minimization

The upstream collector can redact Microsoft 365 job/user names. Keep that feature enabled during acceptance unless the human-readable task name is required to distinguish real backup jobs.

Sanitized fixtures in this repository contain no real tenant IDs, email addresses, credentials, NAS names, public addresses, or production paths.

## Third-party updates

The DSM collector is outside this repository's release boundary. Before changing the supported upstream baseline:

- review the upstream release and source changes;
- verify release artifact hashes from the upstream release metadata;
- compare `/api/v1/status` against the fixtures and parser expectations;
- confirm read-only database behavior and package-user execution remain unchanged;
- run live acceptance before production rollout.

## Reporting diagnostics

Before attaching `/api/v1/status` output to an issue, remove or replace:

- API tokens;
- tenant identifiers;
- usernames and email addresses;
- backup names if sensitive;
- internal hostnames/IPs if sensitive;
- source database paths if they reveal internal structure.
