# OpenAI tunnel Windows service

The tunnel is separate from the MCP listener and the GitHub runner. The same
TradePlans wheel contains the `tradeplans_deploy` package and the
`tradeplans-deploy` command. Install with the `mcp` extra and use the same
management installation and TradePlans environment as the MCP service.
No tunnel is created or registered with OpenAI by this utility.

Follow [local mutual TLS setup](loopback-mtls.md) before starting either service.

## Prerequisites

* Provision the MCP Windows service first (`tradeplans-deploy mcp provision`).
  Keep the same environment selected throughout. Stop any foreground MCP
  process or tunnel before starting their Windows service equivalents.
* Use a dedicated non-admin tunnel Windows user, separate from the GitHub
  runner and the Windows service manager. It needs Log on as a service,
  read/execute access to the trusted Python management installation and local
  tunnel-client.exe, read access to its profile and key, and write access to
  the profile's log directory (a .log file beside the profile). Keep all
  binaries and directories protected from the runner's write access.
* Use the OpenAI tunnel client's initialized `sample_mcp_remote_no_auth`
  profile, matching the selected MCP service port, with a distinct fixed
  loopback health port (default 8080). The profile file must be local,
  available before logon, and not writable by untrusted users. Avoid synced
  or on-demand storage. Do not expose the MCP private keys to
  untrusted callers, including other local users. Separate service accounts
  do not constitute a network access control.
* Use a restricted, newly rotated OpenAI runtime key, not an admin key.
  Never put its value in CLI arguments, a Git repository, profile YAML,
  PowerShell history, a synchronized directory or a machine-wide variable.

The tunnel client supports a `file:` reference for its runtime credential.
Create the local key file yourself; put it in a protected, non-synchronized
directory. Restrict ownership and ACLs of the directory and file to the
tunnel user, SYSTEM, and Administrators. The service checks the key file
owner and DACL at provisioning and startup, but its parent directory must
also be protected to prevent replacement. The runtime must have read access.
Use a local secure input prompt/editor to write only the key (UTF-8, no BOM);
do not enter the value in the shell command. If needed use Windows file
properties or `icacls` from an elevated shell to remove inheritance and grant
only these accounts. A file ACL is not encryption at rest; secure the host
and backups accordingly. Rotate by replacing the protected file contents and
restarting the tunnel.

In the existing profile replace the `control_plane.api_key` environment
reference with a local file reference, for example:

```yaml
control_plane:
  base_url: https://api.openai.com
  tunnel_id: tunnel_REPLACE_WITH_EXISTING_ID
  api_key: 'file:C:\ProgramData\TradePlans\TunnelSecrets\runtime.key'
health:
  listen_addr: '127.0.0.1:8080'
mcp:
  server_urls:
    - channel: main
      url: 'https://127.0.0.1:8000/mcp'
```

Keep the real existing tunnel ID and the rest of the standard sample profile;
the utility does not generate or edit the profile. This initial implementation
supports the simple single-channel direct OpenAI profile, not arbitrary proxy,
stdio, custom control-plane or multi-channel profiles.

## Lifecycle

From an elevated PowerShell, using the same selected TradePlans environment:

```powershell
$env:TRADEPLANS_TUNNEL_EXE = "C:\Tools\tunnel-client\tunnel-client.exe"
$tunnel = "$env:COMPUTERNAME\TradePlansTunnel"
tradeplans-deploy tunnel provision --account $tunnel --profile-file "C:\ProgramData\TradePlans\Tunnel\tradeplans.yaml" --log-level warn
```

Use your actual executable, profile, and Windows account. Enter the runtime
account password at the hidden prompt; it is passed to SCM, not the service
command. The provisioning user is the service manager unless `--operator`
is specified. The service registers stopped and automatically starts at
boot unless `--manual-start` is used. The executable and profile path are
pinned; no interactive environment or API key value is stored in SCM.
Supported logging levels are debug, info and warn (per the tunnel-client
configuration documentation); raw HTTP logging and the browser UI are disabled.
The service writes client logs beside the profile. Secure that directory and
rotate/archive logs separately.

```powershell
tradeplans-deploy mcp start
tradeplans-deploy tunnel start
tradeplans-deploy tunnel status
tradeplans-deploy tunnel restart
tradeplans-deploy tunnel stop
tradeplans-deploy mcp stop
```

SCM starts the dependent MCP service before the tunnel. The MCP service
reports RUNNING after socket bind. The tunnel wrapper additionally attempts
MCP initialize plus tools/list (not tools/call) to establish protocol readiness,
with bounded retries. It launches tunnel-client only after MCP discovery
succeeds, waits up to 35 seconds for local /readyz, and then reports RUNNING.
Incomplete startup or unexpected process exit fails the service.
The tunnel owns the child process tree in a job object and tries a console
shutdown with bounded cleanup. A RUNNING result reflects startup readiness,
not continuous remote polling health; use /readyz, /health?details=true and
a read-only ChatGPT MCP call to verify connectivity. No automatic recovery
retries are configured.

If tunnel startup fails before the client log is created, test local
readiness from a console running as the actual tunnel account:

```powershell
& "$env:TRADEPLANS_ENV_DIR\.venv-infra\Scripts\tradeplans-deploy.exe" tunnel check-mcp --port 8000
```

Set the actual absolute UAT path in that account's console if it is not
inherited. The command uses the same mTLS discovery as the service, without
starting the tunnel or invoking any MCP tool. It returns JSON and exit status
0 for ready or 1 for failure. A dependency import failure (including a denied
native DLL load), missing file, access denial, TLS failure or connection/handshake
failure is reported as a fixed category, not raw exception text. The result
does not check remote connectivity, SCM logon rights or profile permissions.
SCM may still report a generic startup error.

After locally replacing an infrastructure wheel, recheck effective
read/execute permissions for the tunnel runtime on the pinned interpreter
and `.venv-infra`, including native `.pyd` and DLL dependencies. The runner
must remain unable to write either tree. Repair only the intended account's
ACLs; do not grant access to secrets or make these directories writable by
the tunnel. Test with the runtime identity, not an elevated operator token.

SCM will block stopping MCP while the tunnel is running. Stop the tunnel
before MCP maintenance, then start them again in order. Deprovision the stopped
tunnel before removing the MCP service:

```powershell
tradeplans-deploy tunnel deprovision
tradeplans-deploy mcp deprovision
```

This removes only Windows SCM registrations, not OpenAI resources, local
profile/key files, broker credentials, the database, or strategy worker slots.

## Compatibility and UAT

The original strategy native worker module `tradeplans.service_host` remains
the entry point, so already provisioned strategy services do not need to be
registered again solely because of this refactor. Before upgrading a test
installation from an earlier revision of PR #95, use its original CLI to
stop/deprovision MCP and the runner; their new module paths differ. Re-provision
using the new component commands. Foreground MCP can run using
`tradeplans-deploy mcp serve --port 8000` or
`python -m tradeplans_deploy.mcp.server --port 8000`.

Verify actual Windows SCM provisioning, runtime identity/ACLs, no interactive
logon required, dependency startup on clean reboot, both services' shutdown,
the local health endpoints and a read-only remote MCP call. Verify that
failure to initialize MCP or reach tunnel readiness leaves a failed service.
The runner requires its own UAT and must not be stopped while executing a job.

Official client documentation:
https://github.com/openai/tunnel-client/blob/master/docs/configuration.md
