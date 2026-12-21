# Local MCP mutual TLS

The Windows listener and the tunnel client require TLS on 127.0.0.1.
The separate /readyz health listener remains HTTP. The tunnel service
passes certificate **paths** using --mcp.client-cert, --mcp.client-key and
--ca-bundle. No change to the ChatGPT connector or control-plane credentials.
The upstream client adds this CA to system trust for all outbound TLS,
so use a private CA exclusively for this pair. Anyone with a suitable
client certificate from this CA can authenticate. Protect both endpoints
and the CA. Use separate CAs for separate hosts/environments.

## On the Mac

Run from the reviewed checkout. Install Homebrew first if needed.

```bash
brew install openssl@3
export OPENSSL="$(brew --prefix openssl@3)/bin/openssl"
bash scripts/create-mcp-certs.sh "$HOME/TradePlans-signing"
ls -l "$HOME/TradePlans-signing/pc"
```

Enter a new CA passphrase twice and unlock it once per signature. Keep
the encrypted CA key offline and outside sync and source control. The
server IP SAN is 127.0.0.1. The two 365-day leaf keys are unencrypted
for unattended startup. Use encrypted removable media or authenticated
encrypted transfer directly to restricted staging. Compare the CA SHA-256
fingerprint over a separate trusted channel. Never transfer the parent
directory. Transfer only pc/ and remove its staging copies after validation.

## On Windows

Use an elevated local Owner session. Run from the reviewed checkout. The
installer targets the UAT identities Owner and TradePlansTunnel and refuses
to replace an existing directory. Keep the CA out of Windows global trust.

```powershell
$root = 'C:\Users\Owner\tradeplans'
$uat = Join-Path $root 'UAT'
$tunnel = Join-Path $root 'tunnel'
$profilePath = Join-Path $tunnel 'tunnel.yaml'
$python = Join-Path $uat '.venv-infra\Scripts\python.exe'
$deploy = Join-Path $uat '.venv-infra\Scripts\tradeplans-deploy.exe'
& "$tunnel\tunnel-client.exe" run --help 2>&1 |
    Select-String 'mcp.client-cert|mcp.client-key|ca-bundle'
.\scripts\Install-McpTls.ps1 -Source 'E:\pc' -CaFingerprint (Read-Host 'Mac CA SHA256 fingerprint only')
```

Confirm all three flags in the installed version before taking downtime.
The installer checks the public CA fingerprint before creating the TLS
directory or copying private keys. Use the 64 hexadecimal digits from the
Mac output (colon or hyphen separators are accepted). A fingerprint error
does not create a new destination. If a later ACL or write error leaves a
partial directory, inspect and securely remove or archive it manually before
retrying; the installer intentionally never replaces an existing directory.
Verify key ACLs and owner. Only Administrators, SYSTEM and the matching
service identity should be allowed. Keep the runtime API key ACLs intact.
Use the normal UAT environment settings matching the existing MCP registration.
Prepare an operator-reviewed infrastructure wheel containing these changes.
Do not deploy this via the strategy selector. Preserve the old wheel for recovery.
Back up the profile locally alongside it with the same restricted protections.

```powershell
$env:TRADEPLANS_ENV_DIR = $uat
$env:TRADEPLANS_STRATEGY_CURRENT = Join-Path $uat 'releases\current'
$env:SCHWAB_KEYCHAIN_ACCOUNT = 'schwabbot'
& $deploy mcp status
& $deploy tunnel status
& $deploy runner status
```

If any status fails, stop here. Confirm there are no active runner jobs or
worker assignments. Stop the runner if it shares the infrastructure venv.
Run each command separately and verify STOPPED before replacing the package.

```powershell
& $deploy tunnel stop
& $deploy mcp stop
& $deploy runner stop
Get-Service -Name 'tradeplans-*' | Select-Object Name,Status
```

Confirm the old profile contains exactly one matching HTTP URL. Preserve the
existing file ACL by editing in place. Use your actual approved wheel path.

```powershell
$wheel = (Resolve-Path -LiteralPath (Read-Host 'Verified infrastructure wheel path')).ProviderPath
$old = 'http://127.0.0.1:8000/mcp'
$new = 'https://127.0.0.1:8000/mcp'
$text = [IO.File]::ReadAllText($profilePath)
if ([regex]::Matches($text,[regex]::Escape($old)).Count -ne 1) { throw 'Inspect profile manually' }
Copy-Item -LiteralPath $profilePath -Destination "$profilePath.pre-mtls" -ErrorAction Stop
uv pip install --python $python --no-deps --no-index --reinstall $wheel
if ($LASTEXITCODE -ne 0) { throw 'Infrastructure installation failed' }
[IO.File]::WriteAllText($profilePath,$text.Replace($old,$new),[Text.UTF8Encoding]::new($false))
& $python -I -c "from tradeplans_deploy import loopback_tls; print(loopback_tls.ROOT)"
& $deploy mcp start
& $deploy mcp status
& $deploy tunnel start
& $deploy tunnel status
```

Run only on an existing matching installation with unchanged dependencies.
Verify the authenticated readiness handshake through the tunnel and a remote
service_status call. The following negative test must fail the TLS handshake
or close without an HTTP response. Any HTTP response warrants investigation.

```powershell
curl.exe --noproxy '*' --cacert C:\ProgramData\TradePlans-MCP-TLS\ca.crt https://127.0.0.1:8000/mcp
& $deploy runner start
& $deploy runner status
```

Restart the runner only after successful verification. No SCM re-registration
is expected with unchanged executable paths, settings and UAT service images.
Validate Windows ACLs, negative access as runner, and reboot behavior.
Recheck the pinned interpreter and infrastructure package read/execute
permissions under the tunnel account after the wheel replacement, including
native DLL dependencies. Do not relax write permissions or key ACLs.
If startup fails, leave the tunnel and runner stopped while troubleshooting.
Restoring the old HTTP-only build and profile also restores the old exposure.

For rotation, schedule maintenance before leaf expiry, stop tunnel then MCP,
move the old TLS directory into restricted offline storage, provision a fresh
pair and CA, restart MCP then tunnel and repeat the acceptance tests. The
foreground listener uses the same fixed Windows files (on other platforms,
~/.tradeplans-mcp-tls). Protect foreground key access with OS permissions.
