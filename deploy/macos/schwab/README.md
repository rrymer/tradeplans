# Remote Schwab reauthorization

## Existing macOS Apache with Jupyter

Use [httpd-vhosts.conf](httpd-vhosts.conf) for the existing Jupyter and
Schwab host pair. Run the commands from this directory. This option uses
the existing native Apache launchd service and certificates. Skip the
standalone daemon, httpd.conf and certificate generation below. Do not
start a second Apache instance.

The port 80 Jupyter host and its HTTP and WebSocket proxies are unchanged.
Its existing Listen 80 scope is independent of the callback. The HTTPS
listener binds only to 127.0.0.1. No DNS or /etc/hosts change is needed.

### Preflight

Use an approved device. Check the included files, enabled modules, current
listeners, certificate dates and IP SAN before changing anything.

```sh
sudo /usr/sbin/httpd -t -D DUMP_INCLUDES
sudo /usr/sbin/httpd -S
sudo /usr/sbin/httpd -M
sudo grep -nEi '^[[:space:]]*(Listen|GlobalLog|CustomLog|TransferLog|Include)[[:space:]]' /etc/apache2/httpd.conf /etc/apache2/extra/*.conf
sudo lsof -nP -iTCP:443 -sTCP:LISTEN
openssl x509 -in /private/etc/apache2/certs/cert.pem -noout -dates -text | grep -E 'notBefore|notAfter|IP Address'
sudo launchctl print system/org.apache.httpd
```

Confirm the trusted certificate covers IP Address 127.0.0.1. Keep the
existing private key on the Mac. A missing IP SAN or browser warning
requires certificate repair before real consent. Check that the main
configuration includes extra/httpd-vhosts.conf once and enables ssl,
headers, authz_core, authz_host, log_config, proxy, proxy_http and
proxy_wstunnel. If needed, uncomment the corresponding native LoadModule
lines in /etc/apache2/httpd.conf. For example, mod_headers uses
`LoadModule headers_module libexec/apache2/mod_headers.so` with ServerRoot
/usr. Preserve the existing Jupyter settings.

Back up each file you change outside the Apache include tree. Stop if a
command fails. This replacement assumes the two supplied virtual hosts
are the entire active vhosts file. If other HTTPS sites share port 443,
review them before narrowing the binding.

```sh
backup=$(mktemp -d "$HOME/tradeplans-apache.XXXXXXXX")
echo "$backup"
sudo cp -p /etc/apache2/httpd.conf /etc/apache2/extra/httpd-vhosts.conf "$backup/"
```

The supplied vhosts file owns the only `Listen 127.0.0.1:443 https`.
Remove any other active port 443 Listen directive, including wildcard
bindings, after backing up its file. Leave port 80 alone. Do not enable
the sample httpd-ssl.conf for this setup. Check for [GlobalLog](https://httpd.apache.org/docs/2.4/mod/mod_log_config.html#globallog),
which overrides virtual-host log isolation. Exclude this host from any
such logging, request tracing or external request capture before use.
The virtual host overrides normal inherited access logging with a
status-only sink and discards its own error log.

### Install and validate

```sh
root=/private/etc/tradeplans-callback
sudo install -d -o root -g wheel -m 755 "$root" "$root/public"
sudo install -o root -g wheel -m 644 callback.html "$root/public/callback"
sudo install -o root -g wheel -m 644 httpd-vhosts.conf /etc/apache2/extra/httpd-vhosts.conf
sudo /usr/sbin/httpd -t
sudo /usr/sbin/httpd -t -D TradePlansLocalCLI
sudo /usr/sbin/httpd -S
```

Only after both syntax checks pass, fully stop and start Apache for the
listener change. This briefly interrupts Jupyter connections. If the
existing org.apache.httpd service already starts at boot, retain it.
Otherwise enable the native job once, where device policy permits.

```sh
sudo /usr/sbin/apachectl stop
sudo launchctl enable system/org.apache.httpd
sudo /usr/sbin/apachectl start
sudo lsof -nP -iTCP:443 -sTCP:LISTEN
/usr/bin/curl --noproxy '*' -fsSI 'https://127.0.0.1/callback?code=demo%2B&state=test'
/usr/bin/curl --noproxy '*' -sSI https://127.0.0.1/callback/extra
```

Verify only 127.0.0.1:443, HTTP 200 with text/html, no-store and
no-referrer on the callback, and rejection of the extra path. In the
browser open the dummy URL above, verify Copy preserves the full URL,
the address bar drops the query and reload clears the page. Confirm the
dummy query is absent from access logs. Check a Jupyter notebook and
its kernel connection before real use.

### Switch to Mac CLI login or roll back

Both workflows use exactly the same URL. For interactive login on the
Mac, uncomment `Define TradePlansLocalCLI` in the installed vhosts file,
run `sudo /usr/sbin/httpd -t && sudo /usr/sbin/apachectl graceful`, then
start the local CLI login. Comment out the Define and repeat the check
and graceful reload to restore remote mode. No switch is needed for
Windows CLI login or routine remote reauthorization.

For rollback restore the saved httpd.conf, httpd-vhosts.conf and any
other edited includes to their original paths. Check syntax and fully
stop and start the original service. Retain the original key and cert.
Continue with [Windows management](#pinned-windows-management-upgrade).

## Alternative setup for a Mac without an existing Apache service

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
