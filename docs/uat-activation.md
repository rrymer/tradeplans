# UAT integration service

**Cutover gate:** Complete [loopback mTLS](loopback-mtls.md) first.
Verify remote discovery through the tunnel, rejection of a direct connection
without a client certificate, and denial of both private keys to the runner.
Never enable the bridge with an older HTTP listener. Recheck key ACLs after
reprovisioning. TLS authenticates the tunnel, not individual human approvals.

The runner still delivers a bundle under
`incoming/release-<id>-run-<id>-attempt-<n>/`. It cannot authorize, prepare,
or select a release. No scheduled action, GitHub token, network listener or
inbox scan is used by the integrator. The service reads a single named
wheel only after a committed request. A ready candidate is never auto-selected.

## One-time Windows cutover

Use a maintenance window. Start with the selector-based UAT pool, baseline
environment, existing service ACLs and dedicated non-admin TradePlansActivation
account from the earlier bootstrap. This is an operator upgrade to the pinned
infrastructure package, never something a strategy deployment can install.

1. Record current selector and service configuration. Ensure the pool is stopped
   and unassigned. Stop tunnel and MCP with their original CLI and settings.
   Deprovision the tunnel then MCP with the original CLI before changing their
   service payload. Do not remove the worker pool, runner, database or releases.
2. From elevated Windows PowerShell as the MCP operator, preview
   `./scripts/Initialize-UatIntegrator.ps1 -RemoveScheduledTask -WhatIf`.
   Check the task name, action and principal. Run without -WhatIf to disable
   and remove only the recognized legacy task and create a fresh private
   directory. Do not run the old TaskOnly bootstrap again. If an edited task
   fails validation inspect it locally. Confirm no old activation process is
   running. Revoke the dedicated activation PAT, then remove its obsolete
   copies and wrapper from activation-control after verifying their identity.
   The script does not delete secrets or unrelated files.
3. Install the reviewed infrastructure wheel into .venv-infra locally. Grant
   TradePlansActivation Log on as a service. Verify read/execute on the pinned
   interpreter and infrastructure, read on incoming, modify on releases,
   query status/config on worker services, traverse on .locks and read/write
   on the existing pool lock. No strategy database content, broker credentials,
   service control, service creation, or GitHub credentials are needed.
   The local account and runner must be distinct from MCP and worker identities.
4. Store the absolute TRADEPLANS_DEPLOYMENT_DIR in the local operator environment
   configuration for future shells. The script sets it for this shell only.
   It defaults to a fresh private folder in ProgramData outside UAT, reserved
   for deployment.sqlite3, its sidecars, service lock and temporary quarantine.
   Verify the parent cannot be replaced by the runner. Verify effective denial
   under TradePlansRunner for the directory, selector, service code and
   protected release trees. Only MCP and integrator get application write
   access to the bridge. Neither SQLite nor MCP proves human consent.
   Workers need inherited read/execute on releases and no write. Verify the
   runner cannot write .locks or use the MCP endpoint locally.
5. With the normal UAT configuration (including correct Schwab keychain
   account), environment root, selector and deployment directory set, run:

```powershell
$deploy = "$env:TRADEPLANS_ENV_DIR\.venv-infra\Scripts\tradeplans-deploy.exe"
& $deploy integrator provision --account "$env:COMPUTERNAME\TradePlansActivation" --operator "$env:COMPUTERNAME\Owner"
& $deploy integrator start
& $deploy integrator status
```

Reprovision MCP and tunnel using the recorded settings and new CLI. Only MCP
pins the new environment variable alongside its existing settings. Refresh
tool discovery. Confirm release_status reports the local baseline. On first
start this design expects an operator-trusted, protected baseline selected
with the original bootstrap. Existing non-baseline locations without recorded
deployment history cannot be rollback targets. Never rebuild a lost bridge
from runner-controlled inputs.

## Operator protocol

* For an explicit user-supplied UAT prerelease tag, independently verify the
  immutable GitHub release, signed main commit, successful canonical release
  workflow, run attempt, attestations and wheel SHA-256 from the verified build
  manifest. The Actions ZIP digest is **not** the wheel digest. If independent
  evidence is unavailable, stop. Keep the reviewed JSON path list outside the
  repo and runner. Generate it on a trusted workstation with
  `tradeplans-deploy release-manifest <trusted-wheel>`. Review changes before
  updating the external list. Never derive the expected list from incoming.
* Call approve_release(tag, filename, sha256, manifest) where filename is the
  exact inbox-relative POSIX name, for example
  `release-42-run-4-attempt-1/tradeplans-0.5.0.dev3-py3-none-any.whl`.
  This is a new attempt even on retry. No arbitrary directories, discovery or
  wildcard matching. The service checks SHA before parsing, exact package paths,
  bounded pure-Python wheel layout, identity and integer SCHEMA_VERSION.
  A unique selector-compatible directory is used per attempt. Preparation
  copies baseline dependencies into an isolated worker site-packages tree,
  replacing both TradePlans packages without running their code. This tree
  is for the existing base-Python worker bootstrap, not a standalone CLI venv.
  Dependency changes require local maintenance. There is no dependency
  resolution, behavioral testing or guarantee of database compatibility
  beyond schema version equality.
* Poll release_status(request_id) until READY_TO_DEPLOY or failure. Show the
  tag, digest, current version and outcome. Stop and wait for a **new** human
  instruction naming the tag. Call deploy_release(tag) only on that instruction.
  A failed or pending newer preparation blocks use of a stale candidate.
  rollback(version) accepts an explicit previously selected version without v.
  Both operations recheck the protected tree and schema and use the pool lock.
  MCP verifies assignments, an intervening install invalidates the guard, and
  SCM definitions and stopped state are checked at cutover. Use only upgraded
  management clients for assignments. No service starts or order submissions.
  The next authorized strategy start loads the selected packages.
* Inspect release_status for completion. QUEUED means unconfirmed. Approvals
  expire after 60 seconds unclaimed. Claim consumes the manifest and permission
  atomically. A crash after selection is reconciled from current on restart.
  Failures never retry automatically. Correct the cause and explicitly repeat
  the request. Retain the database and previously deployed trees. Remove stale
  incomplete trees only during local maintenance after checking history.
  Keep an eye on disk usage since each attempt can copy baseline dependencies.

## Windows acceptance

With the dev4 infrastructure already provisioned, dev5 is a strategy-only
end-to-end test; no service registration changes or infrastructure upgrade
are needed to exercise the bridge. Record the initial release_status and
strategy_version and verify every worker is stopped and unassigned. Publish
the approved prerelease, confirm its hosted build and delivery, then verify
the independent wheel digest and external manifest before requesting
preparation. Confirm READY_TO_DEPLOY and the unchanged selector. A separate
explicit deployment instruction selects the candidate; confirm release_status
and strategy_version again. Rollback to the recorded baseline requires a
separate explicit request. Do not start a live strategy merely to test the
deployment mechanism.

Exercise service stop/start, offline approval expiry, runner access denial,
substituted wheel rejection, missing manifest entry and retry. Prepare while
a strategy is assigned, confirm deploy refuses, then remove the assignment.
Check the selector is unchanged until a separate deployment. Verify the next
worker version in a controlled UAT session and roll back to the baseline.
Check that neither operation changes MCP, runner, tunnel or service definitions.
