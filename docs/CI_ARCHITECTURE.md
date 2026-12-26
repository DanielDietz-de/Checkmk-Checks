# MKP CI and publication architecture

This document defines the authoritative behavior of repository-wide Checkmk package validation and publication. The workflows and scripts are the executable source of truth; this document explains their security and operational model.

## Objectives

The CI design has two distinct responsibilities:

1. validate source changes with the smallest safe package scope; and
2. publish generated MKP release state without writing directly to the protected default branch.

These responsibilities are deliberately separated. Validation workflows are read-only. Publication starts only after successful full validation and security guarding of `master`, writes to a fixed automation branch, and opens or updates a normal pull request.

## Validation modes

`.github/scripts/detect_affected_packages.py` classifies each pull request into one of three modes.

### `targeted`

Use targeted validation when every relevant change maps unambiguously to one or more active package directories and is confined to that package's non-manifest `src/` or `tests/` tree.

For each selected package, CI:

- runs its tests together with other selected packages to detect collection collisions;
- reruns each selected test directory independently for attributable failures;
- builds only its deterministic MKP archive and checksum; and
- installs and validates only the selected MKPs on the supported Checkmk 2.4 and 2.5 images.

Repository security, metadata, generated-documentation, syntax, supply-chain, and cross-package collision guards remain repository-wide and run in the separate repository guard workflow.

### `full`

Full validation is mandatory when a change can affect more than one package or the selector cannot prove a narrower scope. Full mode runs all package tests, builds all active MKPs, validates every compatible package and manual on both supported Checkmk versions, and exercises the complete publication transaction as a dry run on pull requests.

Full mode is selected for:

- changes to workflows, repository packaging scripts, release tests, shared CI tooling, generators, or release configuration;
- changes to canonical package manifests or retained metadata mirrors (`*/src/info` and `*/src/info.json`), because these can change the package universe, package identity, compatibility, or global destination map;
- generated MKP artifacts or the repository package index;
- renames, copies, deletions, unknown Git statuses, malformed paths, or incomplete comparison data;
- changes outside a known active package or an approved documentation-only path;
- every push to `master`;
- every manual workflow run; and
- every scheduled repository validation.

The selector fails safe: uncertainty expands validation to the full repository rather than skipping checks.

### `none`

Documentation-only changes skip package tests, MKP construction, and Checkmk container work. The existing required job names—including both matrix-expanded Checkmk job names—still run and complete explicit successful no-op steps. This prevents branch-protection rules from waiting indefinitely for checks that were omitted by a job-level condition.

The repository guard still validates immutable dependencies, generated facts, metadata mirrors, code-derived documentation, Python syntax, audit policy, selector tests, and global package invariants.

## Full runtime evidence on master

Only full native matrix tests are eligible. Each image remains digest-pinned.
The fresh complete package index and every verified archive checksum must match.
Targeted or documentation-only PRs cannot supply the full proof. The security
guard, package tests, master build and publication process are unchanged.
See [validation rules](../.github/ci/README.md).

## Selector trust model

Active packages are discovered only from canonical top-level `*/src/info` manifests. User-controlled paths are treated as POSIX repository paths and rejected if they are absolute, contain `..`, contain CR or LF, do not map to a known package, or fall outside an explicitly understood path class.

Rename, copy, and delete operations deliberately force full validation. This avoids under-validating cross-package moves or removals when only one side of the operation appears package-local.

The selector emits structured outputs:

- `mode`: `none`, `targeted`, or `full`;
- `packages`: a JSON array of selected package directories;
- `package-count`; and
- a human-readable reason recorded in the workflow summary.

Git changed paths are read with NUL delimiters. Before values are written to GitHub's line-based `$GITHUB_OUTPUT` file, CR and LF are encoded to literal `\\r` and `\\n`. This prevents a malicious filename or exception message from injecting or replacing downstream outputs such as `mode`.

## Lightweight global collision guard

Targeted runtime validation does not install the 96 unaffected packages. To preserve important repository-wide invariants without defeating the optimization, `tools/ci/check_package_collisions.py` runs in the repository guard for every change.

It rejects cross-package collisions in:

- canonical package names;
- packaged destination paths within the same Checkmk component; and
- statically declared Checkmk registration names, including check plug-ins, agent and SNMP sections, inventory plug-ins, special agents, active checks, check-parameter rules, and agent-access rules.

Python registrations are inspected with the AST rather than regular expressions, so comments, examples, and docstrings do not create false registrations. Dynamic names and registrations constructed indirectly cannot be proven by static inspection; shared changes, package-manifest changes, pushes, schedules, and manual runs therefore continue to receive full clean-site validation.

## Source recognition and documentation checks

Source recognition uses the known extension and, for platform-specific or
extensionless scripts, a bounded read of the shebang. An extension such as
`.linux` or `.aix` must not bypass the changed-code policy. Header probes read at
most 512 bytes and close the file; they do not load complete MKP archives to
classify them.

| Existing gate | Source coverage |
| --- | --- |
| `repository_guard.py` | Changed Python, shell, PHP, Ruby, PowerShell `.ps1`/`.psm1`, and shebang scripts. Recognized package source also triggers the existing requirement for package tests. Python AST rules apply to Python shebangs with platform suffixes. |
| `check_python_syntax.py` | `.py` suffixes regardless of case, Python shebangs regardless of filename suffix, and extensionless legacy files under `checks`. Cache and virtual-environment directories remain excluded. |
| `manage_module_docstrings.py` | `.py` suffixes regardless of case and Python shebangs regardless of suffix. Existing exclusions for tests, fixtures, caches, virtual environments, and build output remain. |
| `full_repository_audit.py` | Known source formats including `.ps1` and `.psm1`, plus recognized shebang scripts. Its separate credential scan continues to inspect tracked repository files, including non-source files. |

These checks do not infer the quality of function documentation from its word
count. Follow the [documentation standard](DOCUMENTATION_STANDARD.md) for contract
review and native PowerShell help. The existing S2D Windows workflow retains its
native Windows PowerShell 5.1 parser and PSScriptAnalyzer checks; source recognition
in the Python guards does not replace a language-native syntax check.

## Read-only validation workflow

`.github/workflows/repository-mkp-ci.yml` has repository read permission only. It never commits or pushes source or generated output.

The workflow preserves the existing required job names while changing their internal scope. This avoids silently invalidating branch-protection configuration or downstream reporting.

For full pull requests and manual runs, the `publication-dry-run` job executes the same release transaction used after merge:

1. finalize canonical release metadata;
2. stage the complete validated artifact set into package directories;
3. regenerate metadata mirrors, README content, package references, and `mkp_index.json`;
4. rebuild the staged repository state;
5. byte-compare every rebuilt MKP with the already validated artifact;
6. require the release configuration to be finalized;
7. reject any changed path outside the documented generated-output allowlist; and
8. stage those verified changes in Git with the same operation as publication, including new artifacts and removal of superseded artifacts.

Both paths use `git add --all -- .` only after verification has checked tracked changes and every non-ignored untracked path. Ignored build output remains excluded. The dry-run patch uses `git diff --binary HEAD` to retain the staged additions and deletions as workflow evidence; it is never committed from the validation workflow.

## Scheduled full validation

`.github/workflows/repository-mkp-schedule.yml` runs weekly at `03:17 UTC` on Sunday and can also be started manually. It contains no duplicate package or Checkmk logic. With only `actions: write` and `contents: read`, it dispatches `repository-mkp-ci.yml` on `master`.

The resulting `workflow_dispatch` run is classified as `full`, so the complete package tests, 97-package build, supported Checkmk matrix, and publication dry-run execute from the same authoritative workflow used by reviewed changes. Scheduled validation never publishes release state because the publication workflow accepts only successful push-triggered validation runs on `master`.

## Publication workflow

`.github/workflows/repository-mkp-publication.yml` is triggered by a successful `Repository MKP validation` workflow run for a push to `master`.

Before it trusts that MKP run, it polls the Actions API for the latest push-triggered `repository-guard.yml` run on the exact same source SHA and requires that guard to complete successfully. Publication therefore cannot proceed from a commit whose package workflow passed while its security, source-integrity, or cross-package guard failed or was canceled.

It then uses the exact source SHA and artifact run that passed validation. Before staging and immediately before updating the automation branch, it verifies that `master` still points to that SHA. If `master` has advanced, the transaction records a non-published result and every later PR or dispatch step is skipped; the newer validation run becomes authoritative.

Publication then:

1. requires the exact source commit's push-triggered security guard to be green;
2. downloads the exact validated full-repository artifact;
3. verifies checksums, package names, versions, archive manifests, safe paths, and complete package coverage;
4. stages and regenerates the release state;
5. rebuilds and byte-compares every package;
6. rejects unexpected source or workflow changes;
7. commits only generated release paths;
8. updates `automation/repository-mkp-release` with `--force-with-lease`;
9. opens or updates a pull request targeting `master`; and
10. explicitly dispatches the repository guard and full MKP validation workflows against the exact automation-branch head.

The workflow never pushes to `master`.

## Exact-head checks for workflow-created PRs

GitHub suppresses most workflow events created with a repository's own `GITHUB_TOKEN`. A release PR opened by the publication workflow therefore cannot rely on the ordinary `pull_request` event to start its required checks.

The publication job explicitly invokes `workflow_dispatch` for:

- `.github/workflows/repository-guard.yml`; and
- `.github/workflows/repository-mkp-ci.yml`.

Both dispatches target `automation/repository-mkp-release`. The MKP selector treats every manual run as full validation. The repository guard resolves a manual-run comparison range from the merge base of `origin/master` and the dispatched head SHA, so changed-code policy is evaluated against the generated release diff rather than an empty event field.

`workflow_dispatch` is an intentional GitHub exception to token-created-event suppression. The resulting check runs are attached to the release branch's exact head commit and must be green before merge.

## Permission model

The validation workflow has only `contents: read`.

The scheduled dispatcher has `actions: write` only to create the authoritative manual validation run and `contents: read` for repository metadata.

The publication job has the minimum permissions needed for its isolated responsibility:

- `actions: write` to inspect the exact source guard, download the validated artifact, and dispatch exact-head release checks;
- `contents: write` to update the dedicated automation branch; and
- `pull-requests: write` to create or update the release PR.

The workflows use `persist-credentials: false` whenever repository content is checked out. A short-lived `GITHUB_TOKEN` is supplied only to explicit Actions queries or dispatches, automation-branch pushes, and pull-request operations. Third-party actions remain pinned to immutable commit SHAs, and Checkmk images remain pinned by digest.

The repository or organization must permit GitHub Actions to create pull requests. If that setting is disabled, publication fails closed at PR creation; do not replace the workflow token with an unmanaged personal token merely to bypass policy.

## Release-staging safeguards

`.github/scripts/stage_repository_release.py` does not extract archives into the working tree. It reads exactly one bounded `info` member from each archive and rejects archives with missing, duplicate, or oversized manifests. The exact validated manifest bytes are written back to the canonical `src/info` path; the staging helper does not reformat or reinterpret the release manifest when publishing it.

It also rejects:

- path traversal or paths escaping the artifact directory;
- artifact paths that do not exactly match package directory, name, and version;
- unsafe package directory, package name, or version tokens;
- duplicate package directories;
- malformed checksum records or checksum mismatches;
- package-index and manifest name/version mismatches;
- symlinked artifacts, package targets, source targets, or manifest targets; and
- partial or unexpected package sets.

Publication requires the artifact package-directory set to equal the active canonical manifest set exactly.

## Determinism and bounded output

`.github/scripts/verify_repository_release.py` requires the staged repository to rebuild to the same validated package identities and identical MKP SHA-256 values. It validates artifact containment independently, rejects unsafe or duplicate index identities, and reads changed Git paths with NUL delimiters so unusual filenames cannot bypass the allowlist.

Only these generated path classes may change during publication, and package-scoped paths must belong to an active canonical package:

- `.github/repository-mkp-release.json`;
- root `README.md` and `mkp_index.json`;
- package `README.md`;
- package `src/info` and retained `src/info.json` mirrors; and
- top-level package `.mkp` and `.mkp.sha256` files.

A release preparation step that attempts to modify executable source, tests, workflows, unknown package directories, or other hand-written files fails and must be introduced through a normal reviewed source PR.

## Concurrency and recursion

Validation and repository-guard concurrency groups include workflow name, ref, and `github.event_name`. Superseded runs of the same event class can cancel one another, but a scheduled/manual run cannot cancel a push run on `master`, and a push cannot cancel the exact-head manual checks dispatched for a generated release branch.

Scheduled dispatch and publication each use a repository-wide serial concurrency group and do not cancel an in-flight transaction.

The publication workflow only performs work for successful push-triggered validation runs on `master`. Pull-request, scheduled, and manually dispatched validation runs may produce a `workflow_run` event, but the publication job rejects them because their event is not `push` on `master`.

After the generated release PR is merged, `master` is fully validated again. Publication then finds no generated diff and exits without creating another release PR.

## Required checks on master

The `master` branch uses classic branch protection. Changes require a pull request,
resolved review conversations, and successful required checks from the GitHub Actions
application (app ID `15368`). The pull request branch must be current with `master`
before merge.
The protection also applies to administrators; force pushes and branch deletion are
blocked. No mandatory approving-review count or code-owner review is added.

The required check names are:

- `guard`;
- `Select validation scope`;
- `Run all package tests`;
- `Build all active MKPs`;
- `Validate all MKPs on Checkmk 2.4.0p34`;
- `Validate all MKPs on Checkmk 2.5.0p9`; and
- `Verify release publication transaction`.

The scope-selection check is required independently so a selector failure cannot be
satisfied by skipped downstream jobs. Documentation-only validation retains explicit
successful package/build/runtime no-op jobs. The publication dry-run check is skipped
when it does not apply; GitHub accepts that completed skipped check. Platform-specific
Windows checks continue to run for their configured paths and are not universal
requirements for unrelated changes.

Release pull requests from `automation/repository-mkp-release` must satisfy the same
required checks before merge. The publisher needs no default-branch bypass.
When supported Checkmk versions or job names change, update these configured required
check names in the same maintenance operation. Do not retain obsolete check names that
can no longer be reported.

## Retired final-audit bootstrap

The August 2026 final-audit reconstruction was a temporary migration of one reviewed
historical source snapshot. Its fixed staging/master commits, archived patch fragments,
and complete-tree manifest do not describe the current repository. Both legacy
`final-audit-orchestrator.yml` and `final-audit-runner.yml` workflows, their two
`final_audit_*` Python helpers, and the old trigger file are retired.

Ongoing repository audits run against current source in `repository-guard.yml`.
`repository-mkp-ci.yml`, its weekly dispatcher, and the generated-output-only publisher
provide the maintained validation and publication path. New audit improvements use
normal source pull requests and these existing checks.

The remaining function-documentation proposal in
[PR #38](https://github.com/DanielDietz-de/Checkmk-Checks/pull/38) was reviewed at
`98c33c69ac24b3a5ddafe6fb05bc17a80e7b0232` against current source after the cleanup.
Its useful source-recognition requirements are implemented in the existing gates
above. The custom multi-language lexer, minimum-word-count policy, automatic
comment normalizer, and bulk source-comment rewrite are deliberately not adopted.
They add maintenance cost, replace useful short descriptions, and reject existing
native PowerShell help without establishing contract accuracy.

The review classified all 590 historical paths. The 562 modified Python files have
identical executable ASTs to the proposal's merge base after excluding docstrings
and shifted type-ignore positions; the other 12 modified source files only change
comments or formatting. No production logic needs to be recovered from that
rewrite. The few manually worded summaries duplicate current README or inline
contracts, and several misstate where validation or output escaping occurs.
The current release-regression tests and source formatting are retained. The
historical branch remains the reference for the reviewed, intentionally superseded
proposal; its old checks do not qualify the replacement implementation.

## Troubleshooting

### Selector unexpectedly chooses `full`

Read the `MKP validation scope` workflow summary. Full mode is expected for shared tooling, canonical package metadata, generated artifacts, renames/deletions, unknown top-level paths, scheduled/manual events, and any comparison failure.

### Selector chooses `none`

Confirm that the change is documentation-only. Repository-wide guards still run, and the package/build/Checkmk jobs should be successful no-ops rather than absent checks. A non-manifest source or test path under an active package must result in targeted mode.

### Cross-package collision guard fails

Treat the reported identity as a repository-wide compatibility defect. Rename the package, packaged destination, or Checkmk registration deliberately and document any migration impact. Do not suppress the global check merely because only one package was edited.

### Scheduled validation did not start

Check the `Schedule repository MKP validation` workflow and its `Dispatch weekly full validation` job. It must have `actions: write`, and `repository-mkp-ci.yml` must expose `workflow_dispatch`. The dispatcher does not itself run package tests; a separate full `Repository MKP validation` run on `master` is the expected result.

### Publication does not create a PR

Check, in order:

1. the source `Repository MKP validation` push run completed successfully;
2. the exact same source SHA has a successful push-triggered `Repository security and supply-chain guard` run;
3. the validated source SHA was still current at both freshness checks;
4. the staged generated state actually differs from `master`; and
5. repository Actions policy permits `GITHUB_TOKEN` to create pull requests.

A no-change result after the generated release PR has already been merged is expected.

### Release PR exists but checks are absent

The publication job must finish its `Dispatch exact-head release validation` step. Confirm that it has `actions: write` and that both workflow files expose `workflow_dispatch`. Do not merge a release PR without the dispatched repository guard and full MKP checks on its current head.

### Publication rejects the artifact set

Do not bypass the check. Investigate missing or extra package directories, mismatched `packages.json` metadata, archive checksums, unsafe paths, oversized manifests, or a non-deterministic build. The full artifact set must be regenerated from the same source SHA.

### Publication reports an unexpected changed path

The release preparation attempted to modify hand-written content or an unknown package directory. Move that source change into a normal PR, add focused tests and documentation, and allow publication to remain generated-output-only.

## Changing this architecture

Any change to the selector, packaging scripts, workflows, release configuration, scheduled dispatcher, collision guard, or publication tests automatically selects full validation. The change must include focused regression tests and keep this document synchronized with executable behavior.
