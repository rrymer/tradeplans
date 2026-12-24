# Remote Schwab reauthorization

## Existing macOS Apache with Jupyter

Use [httpd-vhosts.conf](httpd-vhosts.conf) for the existing Jupyter and
Schwab host pair. Run the commands from this directory. This option uses
the existing native Apache service. Supply a trusted TLS certificate
covering 127.0.0.1 and its key at the paths in the vhost.

The port 80 Jupyter host and its HTTP and WebSocket proxies are unchanged.
Its existing Listen 80 scope is independent of the callback. The HTTPS
listener binds only to 127.0.0.1. No DNS or /etc/hosts change is needed.

### Preflight

Use an approved device. Check the included files, enabled modules, current
listeners and virtual hosts before changing anything.

```sh
sudo /usr/sbin/httpd -t -D DUMP_INCLUDES
sudo /usr/sbin/httpd -S
sudo /usr/sbin/httpd -M
sudo grep -nEi '^[[:space:]]*(Listen|GlobalLog|CustomLog|TransferLog|Include)[[:space:]]' /etc/apache2/httpd.conf /etc/apache2/extra/*.conf
sudo lsof -nP -iTCP:443 -sTCP:LISTEN
```

Check that the main configuration includes extra/httpd-vhosts.conf once and enables ssl,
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
listener change. This briefly interrupts Jupyter connections.

```sh
sudo /usr/sbin/apachectl stop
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

### Local CLI login

Leave the static callback enabled (keep `Define TradePlansLocalCLI`
commented out) for both local and remote authorization. On the Mac, run:

```sh
uv run tradeplans auth login --manual
```

Authenticate in the browser, copy the full callback URL from the static
page and paste it at the hidden terminal prompt. The CLI validates the
redirect and state before exchanging the code and saving tokens in the
local credential store. Paste promptly; the session expires after the
configured login timeout. Do not paste a local callback into ChatGPT.
No Apache reload or Python HTTP listener is needed for manual login.

For the original automatic CLI flow without `--manual`, uncomment
`Define TradePlansLocalCLI` in the installed vhosts file,
run `sudo /usr/sbin/httpd -t && sudo /usr/sbin/apachectl graceful`, then
start the local CLI login. Comment out the Define and repeat the check
and graceful reload to restore remote mode. No switch is needed for
Windows CLI login or routine remote reauthorization.

### Rollback

For rollback restore the saved httpd.conf, httpd-vhosts.conf and any
other edited includes to their original paths. Check syntax and fully
stop and start the original service. Retain the original key and cert.
Continue with [Windows management](#pinned-windows-management-upgrade).

## Pinned Windows management upgrade

Use the [elevated infrastructure updater](../../windows/README.md).
A strategy-only release leaves the MCP listener unchanged. After the update
refresh connector discovery and check for the four authorization tools.
PROFILE_UNAVAILABLE means check SCM query rights, worker identities,
the configured profile and vault access. MCP and all workers must share
the same Windows user and credential profile. Use one listener per profile
and the exact registered redirect `https://127.0.0.1/callback`.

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
