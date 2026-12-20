# UAT prerelease artifact delivery

This is the delivery-only step of #83. It does not install software, execute
the downloaded wheel or dependencies, start/stop services, migrate databases,
or access any brokerage API or credential. The existing runner service
continues to manage the GitHub Actions process only.

## Trust boundary (read before enabling)

The application repository is public. Its current workflows use hosted
runners for PRs and builds; **this does not prevent a fork from proposing a
different workflow that targets a repository-level self-hosted runner**.
Runner labels, YAML conditionals, branch rules, signed commits and deployment
environment approval are not runner-level access control. GitHub advises
against self-hosted runners on public repositories. A persistent runner can
also retain compromised state across jobs.

Do not enable this on a trading host that is exposed to untrusted workflows.
A restricted Windows account and ACLs are necessary but not sufficient:
a local runner process may be able to reach an unauthenticated loopback MCP
listener even when its database and credential files are unreadable. Keep
production and live-capable MCP endpoints inaccessible to the runner.
The intended production boundary remains a private deployment repository with
server-side runner/workflow restrictions (see #83). For a public-repository
UAT experiment, use an isolated disposable/non-trading Windows host with no
broker credentials or accessible live services; otherwise use the local
read-only pull alternative below. Do not mistake a successful artifact
verification for proof the runner has not already been compromised.

Before enabling:

- Verify that main requires reviewed PRs, successful CI and signed commits,
  with no broad bypass; restrict creation and updates/deletion of version
  tags to the maintainer and enable immutable releases.
- Verify actual runner eligibility/access restrictions independently of
  labels (a harmless canary on a separate non-trading host is appropriate).
  Do not permit untrusted PR, fork or feature workflows on the trading host.
  If server-side restrictions are unavailable, use local pull instead.
- Create GitHub environment `uat-delivery` explicitly, restrict deployments
  to protected main, and configure required reviewer approval if supported.
  Do not assume creating an environment automatically enables protection.
- Add the custom label `tradeplans-uat-delivery` only to the isolated UAT
  runner. Do not label any production/general-purpose runner.

## Operator bootstrap

The verifier is a standalone standard-library Python script at
`src/tradeplans_deploy/delivery.py`. After reviewing and merging the PR,
copy the exact reviewed script into an operator-controlled local software
directory **outside** the runner's writable workspace. It can use the
environment-local Python 3.14 runtime if the runner has read/execute
permissions. Install a trusted recent GitHub CLI (`gh.exe`) supporting
`attestation verify` with source-ref, source-digest, signer-digest,
signer-workflow and deny-self-hosted-runners options. Do not download tools
during a delivery job. The runner must not be able to modify this script,
Python, gh, or their dependencies. Run Python with `-I -S` to avoid
ambient Python imports and use absolute paths.

Create a dedicated `UAT\incoming` directory, separate from the active
venv, config, database and secrets. Give only the dedicated runner account
Modify on that directory (not its parent or other UAT resources). For
example, from an elevated PowerShell, after substituting your real UAT
directory:

```powershell
$uat = "C:\path\to\UAT"
$account = "$env:COMPUTERNAME\TradePlansRunner"
New-Item -ItemType Directory -Path "$uat\incoming" -Force
icacls "$uat\incoming" /grant:r "${account}:(OI)(CI)M"
icacls "$uat\incoming"
icacls "$uat"
```

Inspect inherited and effective permissions on the inbox, UAT data, runtime,
and verifier directories; no runner write permissions on executable code,
and no access to brokerage credentials or the trading database. Never add
recursive permissions to the whole UAT root. No service reprovisioning
is needed for delivery.

Configure these GitHub Actions **environment secrets** in `uat-delivery`
(the values are local paths, not credentials; secrets mask them in public
workflow logs). Use absolute paths, no UNC shares or junctions. Do not
commit your host-specific configuration.

| Environment secret | Value |
| --- | --- |
| `TRADEPLANS_DELIVERY_PYTHON` | Absolute trusted base Python executable |
| `TRADEPLANS_DELIVERY_SCRIPT` | Absolute protected copy of reviewed delivery.py |
| `TRADEPLANS_DELIVERY_GH` | Absolute trusted gh.exe |
| `TRADEPLANS_UAT_INBOX` | Absolute dedicated UAT\incoming directory |

Only after the trust-boundary checks, set the **repository-level** Actions
variable `TRADEPLANS_UAT_DELIVERY_ENABLED` to `true`. It is deliberately
unset/disabled by default; enabling it is not a security boundary.
The workflow uses the short-lived read-only Actions token; no personal
access token, signing key or brokerage credential is required.

## Publish and verify

Publish a new immutable GitHub prerelease with a tag exactly matching
`v<package version>`, for example `v0.5.0.dev1`, on a **signed commit
already on canonical main** (GitHub-verified squash commits are allowed).
If the version tag is already used, bump the package version and lock in a
reviewed PR; do not move old tags. A feature/uat tag build, draft, stable
release, failed build or PR does not deliver. Existing prereleases need not
be altered.

The hosted Release wheel workflow builds and uploads the five-file bundle.
The separate default-branch UAT artifact delivery workflow listens for its
completion. Its hosted gate checks the exact current successful run/attempt,
workflow path, maintainer, published immutable prerelease, peeled tag SHA,
GitHub commit verification, main ancestry, build job and exact named
artifact. Only then can the enabled Windows job run. Unlike the build
workflow, this workflow is not loaded from the release tag.

The Windows job invokes the protected local verifier without checkout,
third-party actions or execution of artifact contents. It repeats the
metadata checks over GitHub's API, downloads the exact artifact ID, checks
the ZIP digest and size against GitHub metadata, rejects unexpected or
traversal entries, and verifies all five files separately with GitHub
attestations. Verification pins the canonical repository, build workflow,
exact source tag and SHA, signer SHA and GitHub-hosted runner provenance.
The attested manifest must match the release ID, SHA, tag, exact workflow
run/attempt and wheel name; its digests and SHA256SUMS must match the files.
The verifier checks release eligibility again before staging.

Only a complete verified bundle is renamed into
`UAT\incoming\release-<release ID>-run-<run ID>-attempt-<attempt>`.
Failures leave no staged partial bundle. Retries of the same delivery
reverify the existing directory and never overwrite it; a different build
attempt gets its own directory. Logs identify the release and outcome.
An inbox writable by the runner is not a permanent trust boundary: a future
installer must independently reverify all metadata/attestations and digests
under its own identity before installation. Never automatically execute
anything from the inbox.

## Local pull alternative

On the trading machine, the owner can run the same protected script
manually, using an authenticated GitHub CLI token with read-only access to
contents, Actions and attestations. Supply it as `GH_TOKEN` only for this
process/session; do not store it in source, the inbox, or shell history.
Specify the successful **Release wheel** run ID and run attempt, not the
delivery workflow run. Example (substitute paths and IDs):

```powershell
& $python -I -S $script stage --gh $gh --inbox "$uat\incoming" --run-id 123 --attempt 1
```

This requires no public-repository runner on the trading host. A later
local scheduled puller/private delivery workflow can reuse the same
verifier without allowing untrusted GitHub jobs onto the host.

## UAT acceptance

After configuring the appropriate isolated host, publish a prerelease as
above. Confirm the hosted build and authorization jobs succeed, the
self-hosted delivery job succeeds, and only the expected five files appear
in the inbox. Verify inactive strategy workers, services, installed wheel,
config and database are unchanged. Test a repeated delivery, a stable
release (skip), a UAT tag build (no delivery), and an altered bundle
(rejection, no new directory). Use a disposable system for adverse
runner security tests. No installation, rollback or production deployment
is authorized by this PR.
