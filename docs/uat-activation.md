# UAT strategy release activation

Publishing an eligible immutable GitHub prerelease is the authorization signal
for UAT strategy releases (#83). The public-repository runner delivers to the
inbox only. A separate protected, fixed scheduled task prepares the release,
then selects it for **future** strategy-worker starts. MCP, the tunnel, runner,
management utility and data remain on their independently installed versions.
No service is stopped, restarted or reconfigured by activation; no strategy
is automatically started. Production, remote control-plane upgrades and
migration remain out of scope.

## Layout and trust boundary

Illustrative layout (absolute paths are operator-defined):

```
UAT\
    incoming\                         # runner Modify, task read only
    releases\                         # task Modify; strategy/MCP read only
        current                       # ASCII selector file, not a junction
        baseline\venv\Lib\site-packages
        release-<id>-run-<id>-attempt-<n>\venv\Lib\site-packages
        attempts\                     # durable attempt outcomes
    positions.sqlite3                 # existing data, not touched by activation
    .locks\                           # shared strategy pool lock
    .worker-versions\                 # worker PID/start-time/version reports
management\                           # protected static installation and tools
    activate-uat.ps1
    activation.json
```

The `current` file contains the name of one direct child of `releases`, not a
path or command. We use an atomically replaced selector file rather than a
Windows directory junction (which would require multiple filesystem operations
for a switch). Each worker SCM command executes the fixed base Python,
resolves the selector once before adding site-packages, and imports only the
physical candidate directory. No stable venv is relocated. A release change
does not affect a running process. A shared environment-scoped pool lock
serializes cutover with strategy start/resume and provisioning, and the
activation task requires every provisioned worker to be stopped both before
preparation and just before switching. Running workers defer activation; they
are never stopped by the task.

Use an isolated UAT host as described in [UAT delivery](uat-delivery.md).
The runner's inbox is an untrusted notification source: only bounded,
recognized directory names are examined, never code or contents. The task
independently requests the canonical GitHub build and downloads and verifies
the exact attested artifact into its own protected release root. The eligible
release must be newer than the version selected by `current`. The task must
not have brokerage credentials or database-content access. Neither the runner
nor strategy workers may modify the protected task script, configuration,
selector, release folders, interpreter or tool binaries. The task needs only
read-only SCM inventory/configuration rights, not START, STOP, CHANGE_CONFIG
or administrator rights. The local operator remains the trusted provisioner.

## One-time, local bootstrap

This requires a local shell maintenance window. Install the reviewed management
wheel into a **separate** protected venv; use a trusted, stable base Python
and uv/gh executables readable by the task and worker identities. Keep the
MCP/tunnel/runner on their own static package paths. Install a previously
verified UAT wheel and its locked dependencies into a fresh
`releases\baseline\venv`, using the same base Python used to provision the
strategy services. Do not copy or move the existing venv. The baseline is local
operator authorization, not a remote artifact. Check its installed metadata
and initialize the selector once, for example (with all workers stopped):

```powershell
$env:TRADEPLANS_ENV_DIR = "C:\path\to\UAT"
$releases = "$env:TRADEPLANS_ENV_DIR\releases"
# After installing and checking the verified baseline in its final location:
if (Test-Path -LiteralPath "$releases\current") { throw "Selector already exists" }
Set-Content -LiteralPath "$releases\current" -Value baseline -Encoding ascii
$env:TRADEPLANS_STRATEGY_CURRENT = "$releases\current"
```

Provision the strategy pool with the new static management CLI and the
explicit selector environment variable. Existing static SCM definitions do not
magically become selector-based. Safely retire old stopped, unassigned slots
using their original installation/configuration, then provision the new pool;
never abandon or remove active instances to force a deployment. The CLI pins
this exact selector path and base interpreter into the new SCM definition.
For future shell maintenance, use the same static management installation and
explicit environment variables. Provision the static MCP service from the
new reviewed management wheel with the same selector variable; its own
package path stays static. Follow the existing MCP and tunnel provisioning
runbooks and service dependency ordering for this one-time local change.
The runner remains unchanged. Neither activation nor future strategy releases
re-provision these components.

Give the separate non-admin activation task identity:

- Read/execute access to the protected management installation, fixed script,
  configuration, trusted Python, uv and gh; Modify only to the release root.
- Read access to the dedicated incoming directory, filesystem traversal/read
  attributes for the configured DB path (no database-content access), and
  read-only SCM enumeration/query-configuration for every scoped strategy slot.
- Access to the **same** pool lock file used by MCP/CLI in `UAT\.locks`.
  Bootstrap it using a local service status call, then grant the task just the
  file read/write rights needed for locking. Do not grant Modify on the entire
  UAT root or brokerage credentials. The worker and MCP identities need read
  access to the release root; worker version reports are stored in
  `UAT\.worker-versions`, readable by MCP and writable by strategy workers.
- A separate local read-only GitHub token with contents, Actions and attestation
  access in an ACL-protected file accessible only to the task identity and
  trusted administrators/SYSTEM. Do not store it in the runner's workspace,
  GitHub workflow secrets, script, shell history or task arguments. Rotate it
  locally before expiration.

Copy the reviewed [activate-uat.ps1](../scripts/activate-uat.ps1) file into the
protected management directory (not the runner workspace). Create the sibling
`activation.json` with the actual absolute paths. For example:

```json
{
  "deploy": "C:\\tradeplans\\management\\.venv\\Scripts\\tradeplans-deploy.exe",
  "releases": "C:\\tradeplans\\UAT\\releases",
  "inbox": "C:\\tradeplans\\UAT\\incoming",
  "db": "C:\\tradeplans\\UAT\\positions.sqlite3",
  "base_python": "C:\\tradeplans\\python\\python.exe",
  "uv": "C:\\tradeplans\\management\\uv.exe",
  "gh": "C:\\tradeplans\\management\\gh.exe",
  "token_file": "C:\\tradeplans\\secrets\\activation-token.txt"
}
```

All these paths are fixed local configuration, never request parameters from
MCP or an Actions workflow. With the dedicated task identity, verify the
Windows PowerShell execution policy permits the reviewed local script. Set up
Windows Task Scheduler locally to run **only** this fixed script, with no
arguments, using the non-admin activation identity and `powershell.exe
-NoProfile -NonInteractive -File <absolute protected script path>`. Set a
one-minute repeating trigger, run whether the user is logged on or not, do not
start a new instance if already running, and allow sufficient time for candidate
installation. Do not elevate the task or give MCP authority to run arbitrary
shell commands. The script invokes the static management CLI with fixed paths
and injects the read-only GitHub token for that process only. No new service,
listener, tunnel or webhook is required.

## Candidate preparation and activation

The fixed command is `tradeplans-deploy release activate-next`. A standalone
`release prepare` command is also available for local candidate testing only.
For both, the authorized artifact is downloaded into the protected candidate
root, all five files and SHA256 digests are verified, and the exact version is
installed into a final-location venv using hash-locked binary dependencies and
the verified wheel. No GitHub token or broker settings are forwarded to the
candidate subprocess; smoke checks run against a scratch environment. The
schema and schema version must be unchanged; migrations are local maintenance.
No attempt is made to compare MCP/tunnel implementation compatibility across
versions; check shared contract compatibility as part of release review.

The task selects the newest eligible delivered prerelease newer than the
current version. It records an attempt before preparation. A busy pool defers
without consuming an activation attempt; if a worker begins during preparation,
the prepared candidate remains inactive and can be reverified on a later idle
poll. A preparation failure, failed preflight, interrupted attempt or failed
switch is not automatically retried. The previous release directory and
selector remain available for local diagnosis. A successful switch changes only
the selector; it does not stop or start services. Once selected, the same
release is not deployed again. Archive old notifications to keep the bounded
inbox below 256 entries. Protected `attempts\<release-id>.json` records states
including `preparing`, `prepared`, `activating`, `activated`, and `failed`.

For recovery, stop the scheduled task, ensure all strategy workers are stopped
and no launch is racing, and inspect the current selector and attempt record
locally. The operator can restore a previously verified release name in
`current` with an atomic replacement under the pool lock. Do not delete
active or previous environments. Failed attempts are deliberately not retried
until inspected and explicitly reset locally, or a new eligible prerelease is
published. There is no remote rollback or control-plane deployment operation.

## MCP version reporting and acceptance

After the one-time MCP update, `strategy_version` is a read-only MCP tool. It
reads installed distribution metadata at the selected physical package path **without
importing candidate code** into the static MCP process. It reports configured
version for each recognized selector-based slot, state, observed running
version, and `SELECTED`, `MATCH`, `MISMATCH` or `UNVERIFIED`. The running report
is written by the worker at startup and checked against its current PID and
creation time; missing or stale reports are not treated as verified. The tool
does not accept shell commands, file paths, release tags or activation requests.

On Windows UAT, verify baseline version, publish a newer signed prerelease,
observe candidate preparation and idle activation, confirm MCP/tunnel PIDs are
unchanged, and verify a subsequently authorized strategy start reports the new
version. Test a running worker (deployment defers), invalid artifact (no switch),
failed candidate install (old selector unchanged), repeated polling (no
reinstallation), and an unauthorized/downgrade release (skipped). Perform
adverse tests with no brokerage credentials or live orders on an isolated test
host. Local PowerShell/SCM and actual dependency installation tests remain
required before enabling the scheduled task.
