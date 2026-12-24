# TradePlans

TradePlans is a Python library for defining, validating, monitoring and, ultimately, executing declarative trading strategies. Charles Schwab is the current broker integration. The command-line interface provides account monitoring, market data, analytics, alerts, explicit order submission and strategy previews.

**Development status:** YAML loading, diagnostic execution, synthetic playback, durable journal/recovery primitives and explicit read-only broker adoption are implemented. Explicit `strategy run --submit` can send real orders. Use synthetic playback for offline testing.

## Create a strategy

```bash
uv run tradeplans strategy init ./my-strategy.yaml
uv run tradeplans positions add --plan ./my-strategy.yaml
```

The first command generates a commented, validated equity strategy with entry, stop, target and flat-position rules plus alternative order and option patterns. It refuses to overwrite existing files and performs no broker requests, database initialization or strategy activation. Edit the illustrative prices and symbol before use. The second command validates and previews the definition.

## Library quick start

A strategy can be loaded without brokerage credentials:

```python
from tradeplans import Strategy, get_loader

strategy: Strategy = get_loader("plan.yaml").load()
print(strategy)
```

For example, save this equity-only strategy as `plan.yaml`:

```yaml
strategy:
  id: example
  name: example_workflow
  streams:
    spy: {source: "SCHWAB:SPY", timeframe: quote}
  positions:
    shares: {type: EQUITY, symbol: SPY}
  entry: open
  steps:
    open:
      destination: done
      rules:
        - repeat: ONCE
          when: {ref: positions.shares.is_flat}
          actions:
            - {action: BUY, target: shares, sizing: 1,
               on_failure: suspend, order: {type: MARKET, tif: DAY}}
            - {action: ADVANCE}
    done:
      rules: []
```

Validate the definition from the CLI:

```bash
uv run tradeplans positions add --plan ./plan.yaml
```

This is a preview, not an order submission. See [TradePlan loading and semantics](docs/tradeplan-loading.md) for the complete strategy language, option structures, repeat policies and action failure handling.

## Managed strategies and local MCP

Back up an existing database with `tradeplans db backup`, then run
`tradeplans db migrate` for schema 8. Select the environment before starting
the server or installing a service. Use distinct database paths, credential
profiles and ports for separate environments.

```sh
uv run tradeplans strategy install example.yaml
uv run tradeplans strategy list
uv run tradeplans strategy status example
uv run tradeplans strategy instances example
uv run tradeplans strategy remove example
```

Use the exact `strategy.id` from YAML for start and remove. An instance is one
execution with a separate UUID. Inspect it with `strategy instance <full-instance-id>`.
The CLI registers an existing file in place. MCP accepts YAML text, writes
`strategies/<strategy.id>.yaml` beside the selected database with exclusive creation,
and registers that path. Option validation may require authenticated market data.
There is no update or automatic versioning. Changed bytes prevent execution.
Removal preserves files and history. Archive or rename files yourself before
reinstalling. A previous installation's instances remain available for inspection.

### Dedicated Windows services

Each installed strategy owns one demand-start Windows service until removal,
even while stopped. Starting a new instance or resuming an existing one uses
the same slot. Windows owns process lifetimes. No supervisor daemon is needed.
Linux and macOS continue to create per-strategy systemd user units and launchd
agents respectively.

Select the same environment, credential profile and stable Python installation
in both shells. Verify the absolute database path with `tradeplans db status`.
Use an installed package in a trusted, administrator-controlled environment.
Protect the interpreter, package files, activation scripts and configuration
from changes by less privileged users. Never elevate MCP or the tunnel.
The database and lock directory need read/write access for the controller
and service account. Give the worker read access to installed YAML and access
to its own credential store. Treat anyone who can change the database or
issue management requests as a trusted strategy operator.

In an **elevated PowerShell** window, provision an initial pool. Replace the
example users with real Windows users. Both options default to the current
identity. For separate accounts, specify them explicitly on every maintenance
operation. Choose an ordinary worker user with the Windows **Log on as a
service** right. Provisioning verifies that right at service logon. Error 1385
means the account lacks the required logon permission. Enter its password
once at the hidden local prompt. Never pass it as an argument or in chat.

```powershell
$worker = "$env:COMPUTERNAME\TradePlansWorker"
$operator = "$env:COMPUTERNAME\TradePlansOperator"
tradeplans services provision --count 3 --account $worker --operator $operator
```

The operator receives per-slot query status, start and stop rights. Existing
permissions are preserved. Operators must also be able to enumerate services.
No SCM creation, deletion or service configuration permission is granted.
Provisioning pins the operator's Windows SID in each service command.
Before reporting readiness, each worker grants that user
`PROCESS_QUERY_LIMITED_INFORMATION` on its own process so the controller
can verify creation time. This grant expires with the process. It adds no
memory access, termination or debugging rights. Existing permissions remain
in effect. A failed grant blocks startup and is recorded in `exit_detail`.
Use a normal PowerShell window for all strategy operations and MCP.

```powershell
tradeplans services status
tradeplans strategy list
```

MCP exposes the same read-only capacity and assignments through
`service_status`. When full, install returns `NO_AVAILABLE_SERVICES` before
writing YAML. Remove an inactive strategy or ask an administrator to add slots.
Service names include a hash of the database path and a four-digit slot number.
Keep that path fixed. There is no automatic reallocation or restart.

Use the following commands only for maintenance in an elevated shell.

```powershell
tradeplans services repair --account $worker --operator $operator
tradeplans services deprovision --count 1 --account $worker
```

For slots created before the operator SID was recorded, update the installed
package and run the **repair** command once with the original worker and
operator accounts. Use the original environment and Python installation.
Repair appends the operator SID only to an exact match for the old service
command. Existing strategy assignments and credentials remain intact.
Repeat repair after any busy slots have stopped. Restart MCP as the operator.

Provision adds the requested count. Deprovision selects the highest-numbered
stopped, unassigned slots. Repair restores missing assigned services and adds
missing operator permissions on stopped slots. It skips busy services and
refuses unexpected executable or identity changes. It does not revoke previous
grants or rotate passwords. Inspect status after any partial failure, since
SCM operations are not transactional. Retire slots before changing the
interpreter, environment paths or account. Review any ACL or configuration
drift locally.

**Upgrading from the original Windows alpha.** Back up the database first.
Stop legacy workers and reconcile exposure before upgrading. Retire the old
dedicated service administratively after confirming its exact identity, then
remove the inactive registration and reinstall from the preserved YAML.
Old registrations cannot start on the new pool. A prior failed MCP installation
can retry identical bytes at the same path if the registry records INSTALL_FAILED.
Other existing files still block MCP writes.

### Execution and MCP

Managed workers only run live. Start and resume both require explicit
authorization on every invocation. For foreground simulation, use
`tradeplans strategy run example.yaml --dry-run`.

Only `strategy start <strategy-id> --submit` allows live orders on a fresh run.
Use `strategy resume <full-instance-id> --submit` for a resumable live journal.
Use `strategy stop <full-instance-id>` to stop the worker. This leaves broker orders and positions intact. Reconcile
unresolved orders before resuming. Outstanding ownership or unresolved orders
block removal and fresh trading starts. The manager never automatically restarts a plan.

```sh
uv run --locked --extra mcp tradeplans-deploy mcp serve --port 8000
```

Connect a trusted client to `http://127.0.0.1:8000/mcp` over Streamable HTTP.
This listener has no authentication. Keep it private. Only enable `--allow-live`
when every local caller is trusted to trade. Each live start or resume also
requires the literal boolean `submit=true`. No tool accepts an environment override.

#### Windows deployment runner service

The separate `tradeplans-deploy` command manages MCP, the OpenAI tunnel, and the GitHub Actions runner through the `mcp`, `tunnel`, and `runner` subcommands.
See [Windows runner service setup](docs/deploy-runner.md). See also [OpenAI tunnel service setup](docs/deploy-tunnel.md). It does not deploy
TradePlans or migrate the database.

#### Windows MCP service

Instead of leaving a foreground MCP process running, provision a dedicated
Windows service for the selected TradePlans database. Use the **same
non-admin operator account that already controls the strategy worker slots**
and has access to the configured native credential store. The account needs
**Log on as a service**, access to the installed Python environment, config,
database, and strategy files. Keep the same TradePlans environment variables in
the elevated provisioning shell and subsequent operator shells.

Install TradePlans with the MCP extra first (`uv sync --locked --extra mcp`).
Stop the foreground server before starting the service to avoid a port conflict.
In an elevated PowerShell, provision the service:

```powershell
$operator = "$env:COMPUTERNAME\TradePlansOperator"
tradeplans-deploy mcp provision --account $operator --port 8000
```

Enter the Windows account password at the hidden prompt. The service is
registered stopped, configured to start automatically at Windows boot, and
runs as the specified account, not LocalSystem. Add `--manual-start` to
disable boot startup; add `--allow-live` only to enable explicitly authorized
live strategy starts and resumes. The default disables those live actions.
The HTTP listener is always unauthenticated **loopback only**
(`http://127.0.0.1:8000/mcp` by default); do not expose it directly.
The configured account receives only query-status, start and stop rights
to the MCP service; `--operator` can instead grant those rights to a separate
Windows service manager user.

From a normal PowerShell as that operator, using the same selected environment:

```powershell
tradeplans-deploy mcp start
tradeplans-deploy mcp status
tradeplans-deploy mcp restart
tradeplans-deploy mcp stop
```

Status reports Windows SCM state, PID, and exit codes (not brokerage health).
RUNNING is reported after HTTP startup; check port conflicts and Windows
service errors if startup fails. A successful stop drains the HTTP server
without terminating strategy workers, cancelling brokerage orders or closing
positions. Avoid stopping MCP while a request is in flight. The SCM operation
waits for the requested lifecycle state or reports failure/timeout.

Stop/deprovision the dependent tunnel before stopping/removing MCP.
In an elevated shell, remove only the stopped MCP service with
`tradeplans-deploy mcp deprovision`. This does not remove the configuration, database,
journal, strategies, or worker service slots. Provisioning pins the interpreter,
package directory, selected environment, port and live setting. To change those
settings or relocate the package installation, stop and deprovision from the
original installation, then provision again. The service does not perform
automatic software updates or database migrations.

Read with `list_strategies`, `get_strategy`, `list_instances`, and `get_instance`.
Use `install_strategy(strategy_yaml)`, `start_strategy(strategy_id, submit=true)`,
`stop_strategy(instance_id)`, `resume_strategy(instance_id, submit=true)`, and
`remove_strategy(strategy_id)`. A result includes code, message, environment,
and records. Check code even on a successful MCP transport response. OK on
start means the worker initialized and its PID and creation time were verified.
Inspect status after TIMEOUT or failure before attempting another command.

### Journal and recovery tools

The service reserves an instance ID before the execution journal is activated.
For a failed launch, check `tradeplans strategy instances <strategy-id>` in the
same environment. A row with `journal_present=0` and `journal: null` has no
journal to resume, abandon or reconcile. Check earlier rows for exposure.
If cleanup is the goal, stop any running worker and use
`tradeplans strategy remove <strategy-id>`. Removal preserves YAML and history.
Use `tradeplans strategy status <strategy-id>` to see `blocking_instance_ids`
before removal. These are executions with ownership or an unresolved order. Never abandon a position solely to clear
an error. Abandoning releases local ownership without closing the broker position.

Use the full execution instance ID for recovery. A strategy ID or a unique
prefix will fail. These tools use the server's configured database.

| MCP tool | Behavior |
| --- | --- |
| `journal_status(instance_id)` | Read the current step, suspension and abandonment flags, latest sequence, owned legs and unresolved invocations with linked order IDs if available. |
| `tail_journal(instance_id, lines=20, after=None)` | Return the most recent committed events in chronological order. Omit the instance ID to read across all instances. |
| `reconcile_strategy(instance_id)` | Check a linked order with Schwab. If terminal, record the result and fill projection locally and leave execution suspended. An unlinked reservation requires manual review. |
| `abandon_strategy(instance_id, reason)` | Permanently retire an instance, release its local ownership and record the reason and released legs. Any unresolved invocation blocks abandonment. The installation and journal history remain. |

Journal reads work during execution without credentials. Tail returns 1–100
events per request, or fewer when exhausted. To follow a single instance,
pass the last returned `sequence` as `after`. Across all instances use
`journal_cursor` instead. Start a new global cursor after database replacement
or VACUUM. Set `after=0` to page from the beginning. MCP omits raw order
payloads and broker snapshots. For a continuous local stream use
`tradeplans db tail INSTANCE_ID --follow`.

Stop execution before recovery. Both recovery tools verify the configured
Schwab account and take the journal execution lock. They change local records
even when `--allow-live` is off. Neither submits or cancels orders, liquidates
holdings, or restarts a strategy. Request abandonment explicitly and only
after reviewing outstanding positions. The optional reason defaults to
`Operator requested abandonment`.

### Chat client instructions

Keep lookup and execution in separate user requests. Reject any management
command lacking the literal full target ID in that message, including “resume
that one” and “find it and stop it”. Never infer an ID from a previous response,
even for a single match. Ask for explicit live authorization each time. The
server validates IDs but cannot verify which words the user typed.

A client with Library access can refresh `strategies.json` and `instances.json`
from the list tools after commands and append timestamp, environment, operation,
IDs and result code to `activity.jsonl`. Keep these snapshots separate per
environment. Exclude credentials and YAML. The server has no Library access.
Treat snapshots as discovery aids and query the service for current state.

Run the integration tests with
`uv run --locked --extra mcp python -m unittest tests.test_services tests.test_service_pool tests.test_mcp_server`.

## Package organization

The source lives under `src/tradeplans/`:

| Package | Responsibility |
| --- | --- |
| `strategy` | Immutable strategy definitions, contracts, YAML loading, validation and predicate evaluation |
| `execution` | Strategy runner, broker-neutral order and factory contracts, execution events and recovery startup |
| `brokers.schwab` | Schwab authentication, API access, market data, quotes, order adapter and transport protocol |
| `portfolio` | Position and balance reporting, P&L and option structure inference |
| `analytics` | Technical indicators, metric services and dashboard technicals |
| `store` | SQLite database lifecycle, position records, schema and migrations |
| `monitoring` | Strategy previews, position monitoring, order observations and threshold alerts |
| `integrations` | Notification provider contracts and Gmail implementation |
| `cli` | Application entry point, argument parser, dispatcher, command handlers and output formatting |

The broker-independent strategy and execution contracts are distinct from the Schwab implementation. Some existing reporting and service modules still consume Schwab-native data; additional separation is future work.

Further documentation:

- [Strategy definitions and YAML language](docs/tradeplan-loading.md)
- [Execution architecture and recovery](docs/execution.md)
- [Order entry design](docs/order-entry-uml.md)
- [Database schema](docs/database.md)

## Upgrading from Schwab CLI

The Python distribution and import namespace are now `tradeplans`. Update old `schwab_cli` imports to the corresponding package above. Both the new `tradeplans` executable and the existing `schwab` executable invoke the same CLI.

The default local directory is now `~/.tradeplans/`. Existing installations should stop all TradePlans/Schwab CLI processes, back up the old directory, and move it once (only if the destination does not exist):

```bash
test ! -e ~/.tradeplans && cp -Rp ~/.schwab ~/.schwab-pre-tradeplans
test ! -e ~/.tradeplans && mv ~/.schwab ~/.tradeplans
```

Then edit `~/.tradeplans/config.yaml`: change the old default `DB_PATH` and `DB_BACKUP_DIR` values from `~/.schwab/...` to `~/.tradeplans/...`. Preserve any intentionally customized paths and all other settings. Run `tradeplans init` and `tradeplans db status` to verify the existing database. No schema migration is required solely for this rename. Keychain identifiers, environment variable names, email prefix and command arguments are unchanged.

## Prerequisites

- Python **3.11 or newer**
- macOS Keychain, Windows Credential Manager or Linux Secret Service, for authenticated broker operations only
- An HTTPS local callback configured for `https://127.0.0.1/callback` when using `tradeplans auth login`

The analytics module uses NumPy and pandas; the HTTP client uses the Python standard library. Installation requires a build backend (Hatchling), which your package installer obtains from `pyproject.toml`. Use `uv sync --locked` to install the pinned dependencies.

## Install for development (recommended)

In PyCharm, select your project virtual environment as the Python interpreter. From a terminal with that environment activated, run:

```bash
python -m pip install --editable .
```

This installs both the `tradeplans` and `schwab` executables into that environment. Edits to `src/tradeplans/` are immediately reflected without reinstalling. If the executable is not found, confirm your virtual environment is active or use `python -m tradeplans`.

An equivalent command for a project environment managed by uv is:

```bash
uv sync --locked
uv run tradeplans --help
```

Alternatively, install the CLI as a standalone user tool (requires uv):

```bash
uv tool install --editable .
tradeplans --help
```

For a non-editable install, use `python -m pip install .`.

## Verify installation

```bash
tradeplans --version
tradeplans --help
tradeplans auth status
tradeplans positions list --help
tradeplans positions monitor --help
```

`auth status` reads the local credential store. No live Schwab call is needed to check installation.

### Local credential setup

Existing Mac users can keep their records. macOS may ask you to grant Python
access. On a new machine run these commands under the OS identity that will
run TradePlans. Each set command prompts with echo disabled and replaces one
value. Use a separate `SCHWAB_KEYCHAIN_ACCOUNT` per environment before setup
to avoid sharing tokens between dev and UAT.

```bash
uv sync --locked
uv run tradeplans auth set client_id
uv run tradeplans auth set client_secret
uv run tradeplans auth status
uv run tradeplans auth login
```

If using the [static macOS HTTPS callback](deploy/macos/schwab/README.md)
for remote reauthorization, use `uv run tradeplans auth login --manual`
for local login as well. Copy the full callback URL into the hidden
terminal prompt. No ephemeral callback server or Apache configuration
switch is needed.

Login still requires the HTTPS callback described above. Token refresh writes
to the same store. Windows uses local generic credentials with a distinct
target per namespace and field. Linux needs an accessible session D-Bus and
an unlocked Secret Service collection, including for headless use. No local
plaintext fallback is used. Service accounts need their own provisioning.

To verify native storage without Schwab, set `TRADEPLANS_TEST_NATIVE_STORE=1`
and run `uv run python -m unittest discover -s tests -p test_credentials.py`.
The opt-in test writes, updates and deletes a randomly named dummy record.


## Test

Portable, credential-free unit tests using the standard library:

```bash
python -m unittest discover -s tests -t . -v
```

Explicit, read-only live integration tests (requires configured credentials; may refresh access tokens):

```bash
SCHWAB_LIVE_TESTS=1 python -m unittest -v tests.test_live_api
```

To check the actual *installed console-script* in the active Python environment:

```bash
python -m unittest -v tests.test_packaging
tradeplans --help
```

## Continuous integration (GitHub Actions)

GitHub Actions runs the credential-free unit tests for each pull request and
push to `main`, with Python 3.11 and 3.14 on Linux. You can also launch a run
manually from **Actions → Python tests → Run workflow**.

The workflow also runs a **Ruff lint** job on `src/` and `tests/`. Initially it checks syntax, indentation-related errors, and undefined names (`E4`, `E7`, `E9`, `F821`–`F823`) without requiring a wholesale formatting cleanup. Locally, run:

```bash
uvx ruff check --select E4,E7,E9,F821,F822,F823 src tests
```

The workflow lives in `.github/workflows/tests.yml` and uses `uv sync --locked`
followed by:

```bash
uv run --locked python -m unittest discover -s tests -t . -v
```

Live Schwab tests remain disabled (`SCHWAB_LIVE_TESTS=0`). Do not add brokerage
credentials as repository secrets merely to run routine CI. Review test results
and logs in the PR's **Checks** tab. If the repository has required status
checks configured, GitHub can block merges until those checks pass.

## Notes on credentials and safety

Schwab credentials and tokens are accessed through the native credential store, not packaging metadata. Never commit OAuth secrets, tokens, or account details to Git. Previewing an order is the default; `positions add --submit` can transmit a **live** order.

The CLI exposes `init`, `auth`, `positions`, `monitor`, `analytics`, `options`, and `db` commands. Market-data operations use authenticated **read-only GET** requests and cannot submit orders.

## Position dashboard

The MCP tools below fetch a fresh account snapshot on every call. Ask for a
refresh to fetch another snapshot. Use the local `tradeplans dashboard` command
for a continuously updating terminal display.

| MCP call | Result |
| --- | --- |
| `position_dashboard()` | Holdings, option structure codes, prices, quantities, market values, daily and unrealized P&L, and balances |
| `position_dashboard(symbol="SPY", technicals=true)` | Exact instrument symbol, case insensitive, with five-minute RSI, session volume and ten-day average volume |
| `account_funds()` | Cash, available funds and buying power without quote or history requests |

Each result contains one snapshot in `records`. The UTC `fetched_at` timestamp
marks account retrieval. Quotes are fetched separately and can be delayed.
Filtering by option symbol keeps structure codes inferred from the full
portfolio. Balances always cover the entire account. Missing values are
`null`. The dashboard reports Schwab's daily P&L separately from estimated
unrealized P&L based on signed market value and average cost.
Neither tool returns account numbers, changes local position IDs or places orders.


Use `positions list` for one snapshot, or `positions monitor` to print updates
every 15 seconds (adjustable with `--interval`). Add `--in-place` to explicitly
clear and redraw the same terminal area on each update. The default display omits
the long internal UUID column; use `--include-ids` when you need to reference
a position for monitoring or future position analytics:

```bash
uv run tradeplans positions list
uv run tradeplans positions list --include-ids
uv run tradeplans positions monitor --interval 10 --in-place
uv run tradeplans positions monitor <position-uuid> --include-ids --once
```

Position rows display **Avg trade** (Schwab's position-level `averagePrice`),
**Price**, and **Underlying** alongside quantity, market value, and daily P/L.
Average trade price is taken from Schwab's aggregate position snapshot rather
than reconstructed from individual lots; missing values display `-`. Equity/ETF price uses Schwab's latest quoted trade,
falling back to mark if unavailable. Option price prefers the option **mark**
(falling back to last trade). For options, the Underlying column uses Schwab's
quoted underlying reference and latest underlying quote, falling back to the
option quote's embedded `underlyingPrice`. Missing quotes display `-`, not a
made-up zero. Quotes are batched per snapshot when possible. The current price
may be delayed, and an option mark is a valuation estimate, not an executable
trade price.

`positions monitor` prints successive snapshots unless `--in-place` is set.
The explicit flag emits ANSI clear-screen sequences on each refresh regardless
of terminal detection, so use it only in a terminal that supports ANSI escapes.
With `--once`, no clear-screen sequences are emitted, even with `--in-place`. Ctrl+C stops monitoring. `positions list --json` includes
`currentPrice` and (on options) `underlyingPrice`, but only includes
`localPositionId` when `--include-ids` is supplied.

## Alerts

A read-only polling alert service is available under `monitor alert`.
Unlike `positions monitor` (the account position dashboard), it evaluates
one registered metric against a threshold and sends output to the explicitly
selected destinations:

```bash
uv run tradeplans monitor alert --symbol SPY --metric price --above 600 --stdout
uv run tradeplans monitor alert --symbol '$SPX' --metric price --below 6800 --interval 10 --notify
uv run tradeplans monitor alert --position-id <active-position-uuid> --metric price --above 5 --stdout --notify
```

Specify exactly one of `--symbol` or `--position-id`, exactly one of
`--above` or `--below`, and at least one output flag: `--stdout`, `--notify`,
or both. `--stdout` prints one line per triggered alert; `--notify` sends the
terminal notification request. With both flags, each triggered alert goes to
both destinations. Without either flag, the command fails immediately. The price metric uses a Schwab quote; for an option
position it prefers the mark. A position alert requires an active local UUID,
not an instrument symbol. The default polling interval is 15 seconds.
The optional `--once` evaluates a single sample without sleeping, even if
no trigger occurs. Otherwise the CLI waits until the first trigger.

A CLI alert exits after its first qualifying observation and notification attempts.
Direct Python calls to `alert()` continue by default and rearm after the value crosses back
outside the condition. If no usable quote is available, no notification is
sent and the previous alert state is preserved. Polling cannot guarantee
detection of price touches between samples.

When `--notify` is supplied, notifications are delivered with an **OSC 9 terminal escape sequence**.
In iTerm2, enable notifications for the terminal profile and allow iTerm2
notifications in macOS System Settings. The terminal owns the notification,
so macOS Focus / Do Not Disturb settings govern the eventual presentation.
Terminal emulators that do not support OSC 9 may ignore the request.
The process needs to stay running in a terminal session to poll.

The initial metric registry contains only `price`. Other analytics metrics can
be added later as evaluators that accept an `AlertTarget` and return a number;
the threshold, polling and notification code requires no changes.
The existing `positions monitor` CLI remains unchanged.

## Optional position technicals

Use `--technicals` with either snapshot or monitor to append **RSI 5m**,
**Vol sess**, and **ADV 10d** columns:

```bash
uv run tradeplans positions list --technicals
uv run tradeplans positions monitor --technicals --in-place --interval 30
uv run tradeplans positions list --technicals --json
```

`RSI 5m` is Wilder RSI(14) over regular-session five-minute close prices.
`Vol sess` sums available five-minute volume for the **latest available**
regular US equity session, which may be partial. `ADV 10d` is the mean
of the **previous ten completed daily trading bars**, excluding that session.
When there are too few completed daily bars, an unavailable underlying, or an
unsuitable history response, metrics display `-` rather than invented values.
Volume columns abbreviate thousands (`k`) and millions (`m`).

For option positions, these are **underlying equity** indicators rather than
option-contract volume or RSI. The underlying comes from Schwab's option
quote reference; the system does not guess it from the OCC symbol. Duplicate
underlyings are fetched once per refresh. This opt-in feature makes additional
market-data requests, including two price-history calls per distinct underlying
per refresh, so use an appropriate monitor interval. Metric values use the
latest available regular session and may be stale outside market hours.
The compact **A** column shows **E** for equities and collective investments,
**C** for standalone calls, **P** for standalone puts, **CV** for bear verticals,
**BV** for bull verticals, and **IC** for iron condors (including iron flies).
Unidentified options display **O** and unrecognized non-option assets **?**.

Option strategy codes are **inferred display labels**, not broker-provided
strategy identities. The classifier requires matching underlying, expiration,
balanced opposing quantities, and qualifying strike arrangements. If the
combination is ambiguous, contracts remain labeled C/P individually. The
original contract rows and position UUIDs are preserved, and no combined
spread P&L is implied. Complex books with several overlapping strategies
will need explicitly persisted strategy membership in TradePlans; this
display-only inference is not a reliable basis for automated order execution.

## Application defaults

Operational defaults live in `src/tradeplans/conf.py`. Change the values
there instead of separately editing CLI parser defaults and Python function
signatures. Key settings include `POSITION_POLL_SECONDS` and
`ALERT_POLL_SECONDS` (both initially 15 seconds),
`HTTP_TIMEOUT_SECONDS`, OAuth login timeout, market history defaults,
output limits, RSI period, five-minute bar width, 10-session ADV lookback,
regular US equity session boundaries, and default order parameters.
These are Python module constants, **not** a secrets file or runtime-loaded
user configuration. The existing command-line overrides remain available.
Broker protocol enum sets and invariant validation still belong to the
respective API modules.

### Local configuration (`~/.tradeplans/config.yaml`)

Run `uv run schwab init` to initialize the default configuration and configured
SQLite database without contacting Schwab or reading credentials. Existing config
and current databases remain unchanged. Legacy database protection still applies;
use the explicit backup/relocation and migration workflow below when needed.
The ordinary first-run initialization remains available as well.

Override application defaults without modifying Python source. On the first
normal CLI execution, the application creates `~/.tradeplans/config.yaml` with
all default settings in an editable YAML mapping (directory mode `0700`,
file mode `0600`). An existing configuration file is **never overwritten**.
For example, customize these entries:

```yaml
POSITION_POLL_SECONDS: 30
ALERT_POLL_SECONDS: 15
HTTP_TIMEOUT_SECONDS: 45
DASHBOARD_RSI_PERIOD: 14
DASHBOARD_ADV_SESSIONS: 10
KEYCHAIN_ACCOUNT: "schwabbot"
KEYCHAIN_SERVICE_CLIENT_ID: "client_id"
KEYCHAIN_SERVICE_CLIENT_SECRET: "client_secret"
KEYCHAIN_SERVICE_ACCESS_TOKEN: "access_token"
KEYCHAIN_SERVICE_REFRESH_TOKEN: "refresh_token"
KEYCHAIN_SERVICE_ACCESS_EXPIRES_AT: "access_expires_at"
```

You can delete individual entries to fall back to built-in defaults. Library
imports never create the file. Configuration is read **once per Python
process** and kept as in-memory module values, not re-read on every dashboard
poll. The operating system also caches filesystem reads; there is no need
for a separate system-wide cache. Restart a running `positions monitor`
after editing the file. CLI flags such as `--interval`
still override the configured default. Unknown settings, invalid types,
malformed YAML and unsupported values cause a clear configuration error rather
than silently falling back to unsafe defaults.

Configuration uses **PyYAML `safe_load`**. Normal YAML string syntax,
comments, and aliases work, but the application accepts only a top-level
mapping of supported settings with scalar values. Nested mappings and lists
are rejected by validation. Duplicate mapping keys follow PyYAML's normal
last-value-wins behavior.

**Do not store Schwab passwords, OAuth tokens, client IDs or client secrets
in this file.** `KEYCHAIN_ACCOUNT` and `KEYCHAIN_SERVICE_*` are names
used to look up secrets in the native store, not their values.
Defaults preserve the previously used Keychain service `schwabbot` and
account names `client_id`, `client_secret`, `access_token`,
`refresh_token` and `access_expires_at`. Changing identifiers requires
the corresponding credential records to exist under the new names. Existing
`SCHWAB_KEYCHAIN_ACCOUNT` and `SCHWAB_REDIRECT_URI` environment
overrides remain supported and take precedence over YAML.

## Account funds and position P&L

`positions funds` shows six **reported currentBalances** amounts, in USD,
on one compact line. The same line appears above the position rows in both
`positions list` and `positions monitor`:

```bash
uv run tradeplans positions funds
uv run tradeplans positions funds --json
uv run tradeplans positions list
uv run tradeplans positions monitor --in-place
```

Example: `C:12.5k  T:8.0k  A:7.0k  B:24.0k  O:3.0k  D:50.0k`

Abbreviations: **C** cash balance (`cashBalance`), **T** cash available to
trade (`cashAvailableForTrading`), **A** available funds (`availableFunds`),
**B** buying power (`buyingPower`), **O** option buying power
(`optionBuyingPower`), and **D** day trading buying power
(`dayTradingBuyingPower`). Figures are thousands of USD rounded to one
decimal; `-` means not supplied or unusable, **not zero**. These balances are
not interchangeable and can vary by account type and margin status. JSON
returns full numeric precision and canonical Schwab field names.

For live, single-position unrealized P&L use:

```bash
uv run tradeplans positions list --include-ids
uv run tradeplans analytics calculate --position-id YOUR-UUID --metric pnl
```

`pnl` currently means **unrealized average-cost P&L in USD**, not daily P&L,
cumulative realized trade P&L or a multi-leg strategy ledger. It is computed
from Schwab's signed position market value, signed net quantity, aggregate
average purchase/sale price and contract multiplier (default 100 for standard
options, 1 for stocks). Unknown inputs raise an error instead of generating
a made-up number. Closing commissions, fees, and previously realized executions
are **not** included. This metric is available through
`tradeplans.portfolio.metrics.calculate_position(position_id, "pnl")` for
future TradePlans use and deliberately is not a history metric. Values reflect
the latest fetched Schwab account snapshot, not a continuously executed fill.

## Analytics and market data

After `uv sync`, use `uv run tradeplans` to keep the executable inside the project's managed environment:

```bash
uv run tradeplans analytics history AAPL --limit 5
uv run tradeplans analytics history AAPL --period-type month --period 3 --frequency-type daily
uv run tradeplans analytics history AAPL --start 2026-01-01 --end 2026-06-01 --json
uv run tradeplans options expirations SPX
uv run tradeplans options expirations SPX --include-0dte --json
uv run tradeplans options chain SPX --type PUT --strike-count 5 --limit 10
uv run tradeplans options chain SPX --from-date 2026-12-01 --to-date 2026-12-31 --json
```

### Indicator metrics

`analytics history` uses `--metric price` by default. With `price`, it keeps
the familiar OHLCV history view, `--fields` CSV projection and `--json` raw response.

Use `--metric rsi_N`, `atr_N` or `vwap_session` to calculate the latest
indicator value from Schwab historical candles:

```bash
uv run tradeplans analytics history SPY
uv run tradeplans analytics history SPY --metric price --fields datetime,close,volume
uv run tradeplans analytics history SPY --metric rsi_14
uv run tradeplans analytics history SPY --metric atr_14
uv run tradeplans analytics history SPY --metric vwap_session
```

Indicator output is JSON with `symbol`, `metrics`, `as_of` (Unix
milliseconds) and `sources` (`daily` or `intraday`). RSI uses Wilder
smoothing over daily closing prices; ATR uses Wilder's smoothed true range;
session VWAP is a volume-weighted *typical price of one-minute bars* for the
latest regular US equity trading session, not trade-level VWAP.

Indicator source windows are managed by the analytics service. The raw price
history flags (`--period-type`, `--frequency-type`, `--start`, `--end`,
`--extended-hours`, `--limit`, `--fields`, `--json`) currently apply
only to `--metric price`; combining them with calculated metrics raises a
validation error instead of silently ignoring requested settings. Indicators
currently return the most recent calculated value, not an indicator time series.

Python callers can use `tradeplans.analytics.service.calculate_market` with a
comma-separated selection such as `rsi_14,atr_14,vwap_session`. All requested
metrics sharing a source reuse one historical fetch and one pandas DataFrame.

### Select arbitrary response fields

Use `--fields` with comma-separated, case-sensitive property names to extract
only the columns you need from the API data. No special query syntax or optional
dependencies are needed.

```bash
uv run tradeplans options chain '$SPX' --type PUT --strike-count 5 \
  --fields expirationDate,strikePrice,volatility,delta,openInterest --limit 10

uv run tradeplans analytics history AAPL --fields datetime,open,high,low,close,volume --limit 5

uv run tradeplans options expirations '$SPX' --fields expirationDate,daysToExpiration
```

Output is **CSV on standard output**, including a header, so it can be saved or
piped into other tools:

```bash
uv run tradeplans options chain '$SPX' --type PUT --strike-count 5 \
  --fields strikePrice,volatility,delta > spx-puts.csv
```

For option chains, field names come from each option contract object. Three
additional context fields are available: `side` (`CALL`/`PUT`),
`expirationKey` (the Schwab map key), and `strikeKey`.
Any absent field produces an empty CSV cell. Column order matches `--fields`,
and the existing `--limit` is respected. This is a projection of **returned
data**, not server-side filtering. `--fields` and `--json` are mutually
exclusive; `--json` continues to return the entire raw API response.

The history endpoint contains OHLCV candles rather than historical option
implied volatility. To extract `volatility`, request an option chain.

By default, history displays the last ten returned candles; chain displays the first 20 contracts. `--json` prints the full raw API response for downstream processing. History timestamps are epoch milliseconds; date arguments are interpreted as UTC calendar dates. Zero-DTE expirations are excluded from the concise expiration list unless `--include-0dte` is specified.

Python library entry points live in `tradeplans.brokers.schwab.market_data`: `get_price_history`, `get_option_expirations`, `nearest_expiration`, `get_option_chain`, and `iter_option_contracts`. These are read-only and have no pandas dependency.

Requests, query parameters, frequency constraints, and response fields were checked against the saved Schwab **Market Data Production** documentation. Live API behavior is not tested by the mock unit suite. The additional tests can be run using:

```bash
uv run python -m unittest -v tests.test_market_data
uv run python -m unittest discover -s tests -t . -v
```


## Outbound email (Gmail)

The provider-neutral interface lives in `tradeplans.integrations.provider`; the Gmail SMTP implementation lives in `tradeplans.integrations.gmail`.
`Provider` is a lightweight abstract base class with one abstract method,
`send(message)`. `Gmail(Provider)` is the first concrete implementation.
It is wired into threshold alerts and optional manual order execution notifications, but not the strategy runner.
To explicitly test delivery:

```python
from tradeplans.integrations.provider import send_email

send_email("Test alert", "TradePlans notification test.")
```

Add these settings to your existing `~/.tradeplans/config.yaml`:

```yaml
GMAIL_SENDER: "your-address@gmail.com"
EMAIL_RECIPIENT: "your-address@gmail.com"
```

A blank recipient defaults to the sender. Subjects automatically receive the
`[SCHWAB-CLI]` prefix unless already present. Gmail uses SMTP over verified
TLS on port 465 and requires a Google app password where supported by the
account. Never put passwords in YAML or source control.

Inject the app password through `SCHWAB_GMAIL_APP_PASSWORD` using your
local secret manager, or run `tradeplans auth set gmail_app_password`.
Environment injection takes precedence over the native store. The default
account is `gmail_app_password` in the `schwabbot` namespace.

Submission success means SMTP acceptance, not delivery or a ChatGPT
notification. Failures raise `EmailDeliveryError` without automatic
retries; callers own retry policy and audit logging. No new dependencies.


### Email threshold alerts

```bash
uv run tradeplans monitor alert --symbol SPY --above 600 --gmail-notify
uv run tradeplans monitor alert --symbol SPY --below 550 --stdout --gmail-notify
```

Email is an independent output alongside `--stdout` and `--notify`.
The Gmail provider resolves configuration and credentials before polling.
A CLI alert submits an email on the first qualifying observation and exits.
Direct Python calls can continue and rearm after the condition clears. Missing quotes
do not reset the condition. SMTP submission failures are reported to stderr
without retrying the same event. CLI alerts still exit after the trigger;
continuous Python alerts keep polling. Email delivery is
synchronous, so it may delay the next poll; this is an audit notification
channel, not a real-time execution mechanism.

Python callers may pass an arbitrary concrete `Provider` via
`alert(..., email_provider=provider)` independently of the Gmail CLI flag.


### Order execution notifications

```bash
uv run tradeplans positions add AAPL BUY 1 --price 150 --submit --gmail-notify
```

Without `--submit`, this remains a dry run and sends no email. With
`--submit --gmail-notify`, Gmail credentials are resolved before submission.
After acceptance and recording the broker Location, the command polls
the returned order ID until a terminal state. It sends email on observed
increases in filled quantity, including partial fills, with actual execution
prices, quantities and timestamps when available. Acknowledgment alone
does not trigger email. Without the notification flag, submission returns
as before. Python callers may inject a `Provider` using `email_provider`.

The command waits synchronously until FILLED, CANCELED, REJECTED, EXPIRED
or REPLACED; Ctrl+C stops local monitoring but does not cancel the order.
No execution email is sent for terminal orders with zero fills. Multiple
fills between polls are grouped. Deduplication is in memory. Replacement
and child orders are not followed. Email failures are logged, not retried.
If order retrieval fails or the Location is missing/invalid after acceptance,
a warning is printed; the order may still execute. Never resubmit merely
because monitoring or email failed.


## Local SQLite database

Database configuration is loaded through `conf.py` and optional overrides in
`~/.tradeplans/config.yaml`. Existing configuration files are not overwritten;
missing settings use defaults.

```yaml
DB_PATH: "~/.tradeplans/positions.sqlite3"
DB_BACKUP_DIR: "~/.tradeplans/backups"
DB_TIMEOUT_SECONDS: 15
DB_JOURNAL_MODE: "WAL"
```

Paths expand ~; relative paths resolve from the process working directory.
Journal mode supports WAL or DELETE; the timeout controls SQLite lock waits.
Keep the database on a local filesystem with filesystem locking support.

| Command | Purpose |
| --- | --- |
| `tradeplans db init` | Create a new versioned database (idempotent on current schema) |
| `tradeplans db status` | Show resolved path, legacy location, version and journal mode |
| `tradeplans db migrate` | Apply/adopt migrations in a transaction |
| `tradeplans db schema` | Print the checked-in current SQL schema |
| `tradeplans db backup [destination] [--source path]` | Create a consistent snapshot |

Fresh installations still initialize lazily when first using PositionStore.
Existing unversioned databases must be explicitly migrated; future versions
are rejected. Schema files are shipped with the package. Version 1 adopts
the legacy schema without rewriting UUIDs or pending order rows. Migrations
use SQLite user_version and an immediate transaction. Back up before later
schema upgrades.

### Upgrade from the original database location

Stop all TradePlans workers before relocating. Run `tradeplans db status` to
find the old database (the previous ~/.schwab/positions.sqlite3 if present, otherwise XDG_DATA_HOME/schwab-cli/positions.sqlite3,
otherwise ~/.local/share/schwab-cli/positions.sqlite3). With the default
new path, run:

```bash
tradeplans db backup ~/.tradeplans/positions.sqlite3 --source ~/.local/share/schwab-cli/positions.sqlite3
tradeplans db migrate
tradeplans db status
```

If using XDG_DATA_HOME or a custom DB_PATH, substitute the resolved paths
shown by status. The old database remains intact. Verify the new database
before retiring the original; do not run workers against both copies.
If the configured database is missing and the legacy database exists, the
application refuses to create a fresh, empty database.

### Backup and relocation

```bash
tradeplans db backup
tradeplans db backup ~/Documents/schwab-backups/
tradeplans db backup ~/Documents/my-copy.sqlite3
```

An existing directory or path ending in a slash receives a timestamped
filename. Other paths are treated as explicit filenames. Parent directories
are created as necessary. SQLite's backup API includes committed WAL data;
the snapshot is checked for integrity and published without overwriting an
existing file. Backup publication requires hard-link support on the
destination filesystem. Backups contain trading state: protect them like
the original database.

To relocate, stop workers, back up to the new path, update DB_PATH in YAML,
then run status and migrate before restarting. To recover from a failed
migration, stop workers, retain the failed database for diagnosis, and
point DB_PATH at a verified backup (or a fresh copy of it); never overwrite
a live database. The backup represents a snapshot, not later writes.

See [database schema documentation](docs/database.md) for table and index
semantics.


### YAML TradePlans (preview, simulation and adoption)

Use the same YAML parser from the CLI and from notebooks:

```bash
tradeplans positions add --plan ./plans/example.yaml
```

```python
from tradeplans import get_loader
plan = get_loader("./plans/example.yaml").load()
```

TradePlans declare positions and named steps under `strategy`. Each step
contains ordered rules with a `when` expression, explicit `repeat` policy,
and an ordered `actions` list. Use `when: {op: "*"}` for unconditional
evaluation (distinct from two-operand multiplication). Only
`{action: ADVANCE}`, last in a rule, follows the step's declared destination;
a step without a destination is terminal. Ordinary actions accept
`on_failure: accept` or `on_failure: suspend` (default). Unresolved broker
effects cannot be accepted. Legacy blocks, then/next and STOP are unsupported.
The loader safely parses, compiles and validates the finite plan graph.
Plain strategy runs are read-only diagnostics; `--dry-run` simulates fills. Explicit `strategy run ... --submit` enables the supported durable live actions. `positions add --plan ... --submit` remains disabled. See
[TradePlan loading](docs/tradeplan-loading.md) for the current supported subset.

### Adopt an existing position

Use the [complete adoption example](docs/tradeplan-loading.md#adopt-an-existing-position) with the exact option contract or equity symbol you already hold.

```bash
uv run tradeplans strategy run plan.yaml --submit --once
uv run tradeplans strategy run --list --plan plan.yaml
uv run tradeplans db tail INSTANCE_ID -n 20
uv run tradeplans strategy run plan.yaml --submit --resume INSTANCE_ID --once
```

The first command starts a fresh durable instance and evaluates one update. The resume command restores an existing clean rule boundary, checks the exact YAML hash and reconciles account holdings. Listing is offline and sorts unfinished runs first, newest activity first within each group; unique instance ID prefixes are accepted for resume. Without `--once`, live mode polls until completion, suspension or interruption. The live flag authorizes real orders if a CLOSE rule triggers.

`ADOPT` claims a specified quantity of existing long equity shares or single-leg standard long equity option contracts. It does not buy, sell, cancel, or move securities at Schwab. `account.positions.<alias>.quantity` reports the matching account holding; `positions.<alias>.quantity` reports this instance's attributed quantity. Claims are persistent in SQLite. Do not manually trade the same instruments during management; aggregate holdings cannot establish individual lot attribution. Use `strategy abandon INSTANCE_ID` to permanently release local ownership after reviewing the journal. Test with mocks or an isolated database before adopting real holdings.

### Independent live processes

Run one strategy per process. For example, in two separate terminals, each using
the same local database and credential profile, run one of these commands.
**Each command authorizes real orders.** Use the offline test below for development.

```bash
uv run tradeplans strategy run alpha.yaml --submit
uv run tradeplans strategy run beta.yaml --submit
```

Each invocation stays in the foreground and prints its own instance ID. Start and
stop them separately. Ctrl+C requests a cooperative stop for that process only.
Stopping neither cancels broker orders nor sells positions. Use `strategy run --list`
and an explicit `--resume INSTANCE_ID` after checking the journal. Starting without
`--resume` always creates a fresh ID. Never configure a supervisor to blindly
restart the fresh invocation.

Each active plan must have distinct instruments on that account. This prevents a
second fresh ID from running against the same position. Separate option contracts
may share an underlying. The OS releases locks on exit. Unresolved reservations
still block conflicting submissions and adoptions until reconciled. See
[database coordination](docs/database.md) for scope and failure behavior.

Run the isolated multi-process checks without Schwab or live orders:

```bash
uv run python -m unittest tests.test_process_execution -v
```

The option loader in live mode requires exact Schwab chain metadata; missing or unsupported terms fail closed. Live mode does not support dashboard, synthetic data, or a separate JSONL journal. The live flag authorizes broker writes. See [execution architecture](docs/execution.md#adopt-existing-holdings-read-only-broker-mode) for operational limits.

### Terminal dashboard

`tradeplans dashboard` displays positions and funds every configured `POSITION_POLL_SECONDS` (15 seconds by default). Use `--once`, `--interval`, `--include-ids`, `--technicals`, or `--in-place` to customize it. `tradeplans strategy run plan.yaml --dashboard` attaches the same dashboard to a diagnostic strategy run, with a separate `--dashboard-interval`. The companion stops when the strategy finishes and does not clear strategy output.


### Isolated development and UAT environments

Select an environment directory before invoking either CLI or importing TradePlans:

```bash
export TRADEPLANS_ENV_DIR="$PWD/.test"
uv run tradeplans init
uv run tradeplans db status
```

The directory supplies the default config.yaml, positions.sqlite3 and backups/
paths. A missing configuration is created on explicit initialization, not
import. Existing files are never overwritten. An explicitly selected environment
can initialize an empty database even if a legacy production database exists.
Without overrides the historical defaults and legacy protection remain unchanged.

Precedence: explicit TRADEPLANS_DB_PATH and TRADEPLANS_DB_BACKUP_DIR override
YAML, which overrides the environment-directory defaults. TRADEPLANS_CONFIG_PATH
independently selects the YAML file. Set absolute paths to avoid working-directory
ambiguity; paths expand ~. Restart processes after changing configuration.
Inspect db status before migration. An existing environment YAML can intentionally
point to a database outside its environment directory.

**Local isolation is not broker isolation.** Stored credentials and Schwab
accounts are unchanged unless separately configured; --submit can still place
real orders. Do not use live execution for development testing. For different
credentials, configure SCHWAB_KEYCHAIN_ACCOUNT or KEYCHAIN_ACCOUNT separately.


Local equity watchlists: see [watchlist documentation](docs/watchlists.md).


Persistent OHLCV: see [time series](docs/timeseries.md).
