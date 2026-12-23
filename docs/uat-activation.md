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

## Prepare and activate a release

Independently verify the immutable GitHub prerelease, signed main commit, canonical build workflow, attestations, exact run attempt and wheel SHA-256. The Actions ZIP digest is distinct from the wheel digest. Generate the expected package path manifest on a trusted workstation with `tradeplans-deploy release-manifest <trusted-wheel>`; keep it outside the runner and inbox.

1. Call `approve_release(tag, filename, sha256, manifest)` with the exact inbox-relative wheel path (such as `release-42-run-4-attempt-1/tradeplans-0.5.0.dev3-py3-none-any.whl`). The integrator validates the digest, package paths, wheel layout, identity and schema version, then copies baseline dependencies and replaces the TradePlans packages in a new isolated worker tree without executing wheel code.
2. Poll `release_status(request_id)` until READY_TO_DEPLOY. Preparation leaves the current selector unchanged. Approval expires after 60 seconds if unclaimed; a failed or pending newer preparation blocks stale candidates.
3. Separately call `deploy_release(tag)` to select the prepared tree. The service rechecks the protected tree, schema, assignments and stopped workers under the pool lock. The next authorized strategy start loads the selected packages.
4. Inspect `release_status` and `strategy_version` to confirm the selected release. `rollback(version)` selects a previously deployed version (without the v prefix), subject to the same guards.

Preparation uses baseline dependencies; changes to dependencies require local maintenance. Deployment and rollback leave service definitions and the database unchanged and do not start workers. Failed requests require a new explicit attempt. Retain previously deployed trees for rollback.

