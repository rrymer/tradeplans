# TradePlans deployment runner service (Windows)

`tradeplans-deploy runner` manages **only the GitHub Actions runner
process**. It never deploys TradePlans, upgrades an environment, runs a
database migration or interacts with Schwab. It is a separate console command
in the TradePlans wheel (install it into a dedicated, administrator-controlled
deployment environment rather than the live application environment).

## Prepare the runner

Download and configure GitHub's Windows x64 runner under a dedicated,
non-admin Windows runner user. Prefer a restricted private deployment repository. If using the public
TradePlans repository, never allow pull request or other untrusted workflows
to run on the persistent trading-host runner. A release-only deployment workflow
is not by itself a runner-level security boundary. Configure the runner in foreground
mode (do **not** choose GitHub's optional built-in Windows service mode).
Do not start `run.cmd` manually once the TradePlans runner service is active.
The utility refuses a missing `run.cmd`, missing runner configuration
(`.runner`) or a runner marked as a GitHub-native service (`.service`).

The runner account needs **Log on as a service**, access to its own runner
directory and permission to read the deployed management utility's Python
installation. Do not give it access to TradePlans brokerage credentials,
database or unrestricted administrative/service-configuration privileges.
The separate Windows service manager account receives only status, start and
stop rights for this service. Provisioning rejects local Administrators
membership for the runner identity and rejects using that identity as the
service manager.

From an elevated PowerShell using the installed management utility:

```powershell
$env:TRADEPLANS_RUNNER_DIR = "C:\actions-runner"
$runner = "$env:COMPUTERNAME\TradePlansRunner"
tradeplans-deploy runner provision --account $runner
```

Replace the example directory and account with the real local runner directory
and dedicated runner user. Optionally pass `--operator DOMAIN\User` to grant a
different service manager (defaults to the provisioning Windows user).
Enter the runtime user's Windows password at the hidden prompt. The password
is passed directly to Windows SCM, not stored in runner configuration or passed
on a command line. The runner directory is pinned into the service definition
at provisioning, so the service does not need your interactive shell's
environment variable at boot. Registration leaves the service stopped;
it starts automatically at Windows boot unless `--manual-start` is supplied.

## Lifecycle commands

From the service manager's normal PowerShell:

```powershell
tradeplans-deploy runner start
tradeplans-deploy runner status
tradeplans-deploy runner restart
tradeplans-deploy runner stop
```

Windows reports the state and PID of the wrapper (service name
`tradeplans-deploy-runner`); RUNNING means the `run.cmd` child was launched,
**not** that GitHub reports the runner online or available. Check the runner
status and job activity in GitHub. Only stop/restart when the runner is idle:
stopping sends a console shutdown signal to the runner process group, which
can cancel in-progress jobs. The wrapper contains the child process tree in
a Windows Job Object and waits up to 45 seconds for it to exit before cleaning
up remaining children. A failed shutdown is reported as a service error.
The GitHub runner's own diagnostics remain under its `_diag` directory.
Unexpected runner exit is a service failure; this iteration does not
configure automatic recovery retries.

In an elevated shell, remove only the stopped service:

```powershell
tradeplans-deploy runner deprovision
```

Deprovision removes the SCM registration only; it does not deregister the
runner from GitHub or remove its files. Re-provision using the original
management installation to change the runner directory or service identity.
No application deployments are triggered by these commands. The actual
runner service and GitHub connectivity must be verified on Windows before
enabling any deployment workflow.

The opt-in [UAT artifact delivery workflow](uat-delivery.md) is separate
from the runner service lifecycle. Read its trust-boundary and bootstrap
requirements before enabling it; the public-repository runner must not be
treated as isolated from untrusted workflows merely because delivery is
release-gated.
