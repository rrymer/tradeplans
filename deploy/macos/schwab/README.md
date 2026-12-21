# Remote Schwab reauthorization

## One-time Mac setup

Use only on an approved Mac with native Apache 2.4, SSL support, permission to
install a system LaunchDaemon and permission to trust a local self-signed
server certificate. The receiver owns 127.0.0.1:443. If another listener
already covers this address, resolve the conflict first. In particular, a
local CLI reverse proxy on the same socket cannot coexist with this listener.
The Windows CLI is unaffected. Leave the system Apache site disabled or
unchanged. Do not include this configuration from another site.

Run from this directory. Inspect the files first. Stop on any error.
Verify the listener check shows no conflicting service.

```sh
sudo lsof -nP -iTCP:443 -sTCP:LISTEN
/usr/sbin/httpd -v
```

Create the private key on this Mac only. The files under the web root contain
only the extensionless static HTML page. The key stays outside it. Trust
only this leaf for SSL with the loopback host constraint. Inspect the IP SAN,
dates and fingerprint before accepting the trust prompt.

```sh
root=/private/etc/tradeplans-callback
job=/Library/LaunchDaemons/local.tradeplans.callback.plist
sudo install -d -o root -g wheel -m 755 "$root" "$root/public"
sudo install -o root -g wheel -m 644 callback.html "$root/public/callback"
sudo install -o root -g wheel -m 644 httpd.conf "$root/httpd.conf"
sudo install -o root -g wheel -m 644 openssl.cnf "$root/openssl.cnf"
sudo sh -ec 'umask 077
  cd /private/etc/tradeplans-callback
  test ! -e loopback.key
  /usr/bin/openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 180 \
    -config openssl.cnf -keyout loopback.key -out loopback.crt
  chmod 644 loopback.crt'
/usr/bin/openssl x509 -in "$root/loopback.crt" -noout -text -fingerprint -sha256
sudo /usr/sbin/httpd -t -f "$root/httpd.conf"
plutil -lint local.tradeplans.callback.plist
sudo security add-trusted-cert -d -r trustRoot -p ssl -s 127.0.0.1 \
  -k /Library/Keychains/System.keychain "$root/loopback.crt"
sudo install -o root -g wheel -m 644 local.tradeplans.callback.plist "$job"
sudo launchctl bootstrap system "$job"
sudo launchctl print system/local.tradeplans.callback
sudo lsof -nP -iTCP:443 -sTCP:LISTEN
/usr/bin/curl --noproxy '*' -fsSI https://127.0.0.1/callback
```

Check for only the loopback listener for this daemon, HTTP 200, HTML,
no-store and no-referrer. Never bypass a browser trust warning. Test in
the intended browser with `https://127.0.0.1/callback?code=demo%2B&state=test`.
Verify that the address bar loses the query, Copy preserves it exactly and
reload clears the field. Other paths must not serve the page. If startup
fails, check syntax, module paths and port ownership before trying consent.
Errors and access logs are intentionally suppressed.

The daemon starts at boot. Renew before 180 days or after key compromise.
To uninstall or rotate, verify the certificate fingerprint against the one
installed, then run the following with the same root and job variables.
Remove the matching old certificate in System Keychain if still present.
For renewal repeat setup. No daily startup is needed.

```sh
sudo launchctl bootout system "$job"
sudo security remove-trusted-cert -d "$root/loopback.crt"
sudo rm "$job" "$root/loopback.key" "$root/loopback.crt"
```

## Pinned Windows management upgrade

An ordinary approve/deploy or rollback changes worker code only. Schedule
a management outage with local recovery access. Follow the existing
[UAT provisioning conventions](../../../docs/uat-activation.md). Do not
rerun the initial pool bootstrap, migrate SQLite or move the selector.

1. Record MCP and tunnel service definitions, running/start modes, accounts,
   operator, port, live flag, TLS ACLs, current worker version and original
   venv. Confirm the pool is idle. Compare MCP and every worker StartName
   by SID. They must use the same Windows vault user, config file and
   SCHWAB_KEYCHAIN_ACCOUNT. Verify SCHWAB_REDIRECT_URI is exactly
   `https://127.0.0.1/callback` in the app and host settings. Separate
   accounts require an explicit provisioning decision. Do not copy secrets
   across accounts or grant access to another user's vault.
2. Build and verify a trusted wheel containing this change. Stage a separate
   pinned management venv on the same base Python with the mcp extra and
   approved dependencies. Grant the MCP account read/execute. Retain the
   previous installation for rollback. Use the identical provisioning
   environment including TRADEPLANS_CONFIG_PATH, TRADEPLANS_DB_PATH,
   TRADEPLANS_ENV_DIR if set, TRADEPLANS_STRATEGY_CURRENT,
   TRADEPLANS_DEPLOYMENT_DIR and both Schwab settings. Keep the current
   tunnel, integrator, runner and worker definitions and TLS material.
3. From elevated PowerShell with the recorded environment, set $Old and
   $New to the respective absolute tradeplans-deploy.exe paths, $Account,
   $Operator and $Port to the recorded values, and $Live and $Manual to
   the original Boolean MCP settings. For the normally running pair,
   execute one command at a time and stop on any failure.

```powershell
& $Old tunnel stop
& $Old mcp stop
& $Old mcp deprovision
$Options = @('mcp','provision','--account',$Account,'--operator',$Operator,'--port',"$Port")
if ($Live) { $Options += '--allow-live' }
if ($Manual) { $Options += '--manual-start' }
& $New @Options
& $New mcp start
& $New mcp status
& $Old tunnel start
& $Old tunnel status
```

4. As the authorized tunnel client identity run
   `& $Old tunnel check-mcp --port $Port` with the original tunnel environment.
   Refresh connector discovery, check all four tools, compare strategy_version
   with the baseline and call authorization_status. PROFILE_UNAVAILABLE means
   check SCM query permissions, pool presence, SID, worker command, profile
   settings and vault access locally. The listener verifies the process
   token, SCM owner and expected worker command including the profile on
   begin and completion. Keep one listener process per profile. No new
   release-manifest paths are required under src.
5. For rollback stop the original tunnel, stop and deprovision the new MCP
   with $New, provision the original with `& $Old @Options`, restore the
   original running states and repeat connectivity checks. This leaves
   native credential writes in place.

## Operator flow

Start with authorization_status and a begin/cancel test. A status result
reports presence only. Request begin_authorization when ready. Open the
returned Schwab link, consent, click Copy and paste the unmodified URL
into the same chat. Invoke complete_authorization immediately without
another status lookup or echoing the URL. Confirm OK and check status,
then use a read-only account_funds request to verify broker access. At
the next authorized worker run confirm the same vault works there.
Never start a strategy as an authorization test.

The pending state expires after 180 seconds from begin. It is lost on MCP
restart. Every submitted callback string consumes the pending attempt,
including invalid state or denial. Cancel before exchange to abandon it.
The broker clock starts separately at code issuance. A
[third-party implementation](https://github.com/dcsoft4/schwab_cli/blob/main/gen_refresh_token.py)
reports roughly 30 seconds. No public Schwab guarantee was verified.
Chat, tool approvals or lock contention may take too long. After failure
start fresh. If a response is lost, check status before starting again.
Credential Manager writes are separate. A backend failure can leave
partial records. Inspect status and repeat consent after correcting it.

The page has no storage or outbound requests. History replacement is
best effort. The URL can remain in browser tooling, clipboard history,
chat and tool records. Disable clipboard sync and request-body tracing,
avoid debug logs and clear the clipboard after use. Only the temporary
callback belongs in chat. Never send client secrets or bearer tokens.
