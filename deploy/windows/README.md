# Update pinned TradePlans infrastructure

Use one **elevated PowerShell** window on the Windows UAT host. This is a
local maintenance operation for an existing selector-based installation.
It replaces the TradePlans wheel in the pinned environment and restarts
the services that were running. SCM registrations, logon accounts, ACLs,
service arguments, mTLS material, worker selector and database are retained.
No service passwords are required. Ordinary strategy releases still use
the [integrator](../../docs/uat-activation.md).

## Prepare the environment file

Use an administrator-controlled checkout and an operator-writable directory
outside the runner inbox, releases and service accounts' write access.
Run from the checkout root. Adjust the UAT root to match the installation.

```powershell
$env:TRADEPLANS_ENV_DIR = "$env:USERPROFILE\tradeplans\UAT"
$env:TRADEPLANS_DB_PATH = Join-Path $env:TRADEPLANS_ENV_DIR 'positions.sqlite3'
$Scripts = Join-Path $env:TRADEPLANS_ENV_DIR '.venv-infra\Scripts'
$Python = Join-Path $Scripts 'python.exe'
$Update = (Resolve-Path '.\deploy\windows\update_infrastructure.py').Path
$Config = Join-Path $env:USERPROFILE 'tradeplans-infrastructure.json'
& "$Scripts\tradeplans.exe" init --infrastructure $Config
```

This init mode exports the selected MCP service's non-secret environment
without initializing a database or catalogs. It refuses to overwrite a
file. For the first upgrade, if the installed CLI predates the option,
run the same CLI from the reviewed checkout instead of the last command.

```powershell
& $Python -I -c 'import sys; sys.path.insert(0,sys.argv.pop(1)); from tradeplans.cli.main import main; sys.exit(main())' (Resolve-Path '.\src').Path init --infrastructure $Config
```

Review the generated JSON or supply it yourself. Use the actual values from
provisioning. The seven keys below are the entire allowlist. No secrets,
shell commands, executable paths or arbitrary process variables belong here.

```json
{
  "TRADEPLANS_ENV_DIR": "C:\\Users\\Owner\\tradeplans\\UAT",
  "TRADEPLANS_CONFIG_PATH": "C:\\Users\\Owner\\tradeplans\\UAT\\config.yaml",
  "TRADEPLANS_DB_PATH": "C:\\Users\\Owner\\tradeplans\\UAT\\positions.sqlite3",
  "TRADEPLANS_STRATEGY_CURRENT": "C:\\Users\\Owner\\tradeplans\\UAT\\releases\\current",
  "TRADEPLANS_DEPLOYMENT_DIR": "C:\\ProgramData\\TradePlans\\activation",
  "SCHWAB_KEYCHAIN_ACCOUNT": "schwabbot",
  "SCHWAB_REDIRECT_URI": "https://127.0.0.1/callback"
}
```

The updater sets these variables only in its own process before importing
TradePlans and compares them to the pinned SCM payload. Changing service
settings or dependencies requires a separate maintenance plan.

## Preview and apply

Use two independently authenticated release wheels and their approved
SHA-256 digests. Verify provenance using the existing release process
before running elevated code. Never use a digest computed solely from
an untrusted delivery. Keep the exact previously installed wheel available
for recovery. The updater checks its version and package files against
the current installation. Use a trusted local uv.exe and absolute paths.

Schedule downtime. Leave the worker pool stopped, the release queue idle
and the Actions runner free of jobs. Close other CLI sessions using this
venv. The MCP listener and tunnel will be unavailable during the update.

```powershell
$Uv = (Get-Command uv.exe -CommandType Application).Source
$NewWheel = Read-Host 'Absolute path of approved new wheel'
$NewHash = Read-Host 'Approved new SHA-256'
$OldWheel = Read-Host 'Absolute path of installed version wheel'
$OldHash = Read-Host 'Approved previous SHA-256'
$Options = @('-I', $Update, $Config, '--uv', $Uv, '--wheel', $NewWheel,
             '--sha256', $NewHash, '--previous', $OldWheel, '--previous-sha256', $OldHash)
& $Python @Options
if ($LASTEXITCODE -ne 0) { throw 'Preflight failed' }
```

Check the reported environment, services, initial states and versions.
The dedicated runner is left alone when it uses a separate environment.
A shared runner is included in the outage. Apply in the same terminal.

```powershell
& $Python @Options --apply
if ($LASTEXITCODE -ne 0) { throw 'Check updater output and service states before proceeding' }
```

The updater stops tunnel, MCP, integrator and any shared runner in that
order, skipping stopped services. It rechecks the pool and queue, performs
an offline wheel-only reinstall, runs uv pip check and fresh imports,
then restores prior running states in reverse order. Verify connector
discovery, authorization_status, release_status and strategy_version.
Check the unchanged selected version. Local tunnel check-mcp requires
the original authorized client identity. Keep the private key ACL intact.

## Recovery

An install or restart failure triggers an attempt to reinstall the previous
wheel and restore the starting states. The command exits unsuccessfully even
if recovery succeeds. After a successful upgrade, roll back by swapping the
wheel paths and hashes in the preview and apply commands. Use the same config.

In-place replacement is not crash-atomic. If recovery itself fails or the
machine loses power, keep affected services stopped. From the elevated shell
with the original variables, restore the already verified previous wheel.

```powershell
if ((Get-FileHash -LiteralPath $OldWheel -Algorithm SHA256).Hash -ne $OldHash) { throw 'Unexpected rollback wheel' }
& $Uv --no-config --offline --no-cache pip install --python $Python --no-index --no-deps --reinstall --link-mode copy $OldWheel
if ($LASTEXITCODE -ne 0) { throw 'Recovery failed' }
& $Uv --no-config --offline pip check --python $Python
if ($LASTEXITCODE -ne 0) { throw 'Dependency check failed' }
```

Restore only previously running services through SCM, starting a shared
runner first if applicable, then integrator, MCP and tunnel. Verify discovery
again. No worker start, strategy deployment or schema migration is involved.
