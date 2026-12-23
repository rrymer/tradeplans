# Strategy runner: execution lifecycle and persistence

A Strategy defines the steps, rules, and actions. StrategyRunner evaluates the definition; the SQLite journal persists execution state and ownership. Schwab is authoritative for order status and fills.

## Runner lifecycle

`StrategyRunner.update()` refreshes observations, evaluates all predicates, chooses the first eligible true rule, and executes its actions in order. A terminal step returns completion without fetching observations; an ADVANCE into that step reports completion on the following update. Cooperative shutdown also stops new work.

A rule's repeat policy applies to its entire action list: ONCE disarms after invocation, ON_FALSE rearms after a subsequent false observation, and ALWAYS is eligible again after a resolved pass. ADVANCE follows the declared destination. LOG records an event, ADOPT claims existing holdings, and trade actions go through the configured order factory.

The order adapter reserves an action in the journal before submitting, links the broker order ID, and polls synchronously for status. Working and partially filled orders remain pending. A resolved unsuccessful action follows its failure policy; unresolved broker effects or failed journal writes suspend execution.

## Startup and recovery: construct a coherent runner

A fresh live run creates an instance ID and journals the exact definition hash. Resume restores the existing instance, verifies the definition and account, and reconciles ownership and orders. Execution locks prevent multiple active runners for the same instance. Unresolved reservations prevent conflicting orders or adoption.

| Journal state | Recovery |
| --- | --- |
| Clean rule boundary | Resume the matching definition after account reconciliation. |
| Linked unresolved order | Inspect the journal and reconcile the known broker order. |
| Unlinked reservation | Manual broker review is required; do not resubmit. |
| Reconciled terminal fill with an incomplete rule | Use the explicit forced continuation procedure if eligible. |
| Abandoned instance | Start a new instance; the old instance is permanently retired. |

See [database schema and coordination](database.md) and the recovery commands below.

## Schwab HTTP transport

`tradeplans.brokers.schwab.transport.SchwabHTTPTransport` implements the
`SchwabTransport` protocol. Construct it with a specific encrypted account
identifier, or explicitly resolve the unique configured account with
`SchwabHTTPTransport.from_unique_account()`. The account binding is fixed
for subsequent requests; each request obtains a current access token.

The saved Schwab Trader API documentation specifies POST orders (201 with
Location), GET order by ID (200 with JSON), and DELETE order by ID (200 with
an empty body). The transport validates these response contracts, including
the account and positive int64 order ID in the creation Location header.
It does not follow redirects, retry writes, or log response bodies.

Documented HTTP client rejections raise `SchwabRequestRejected`. Network
failures, unexpected write responses, server failures, and missing or invalid
creation identifiers raise `SchwabOutcomeUnknown`. Neither exception is a
normalized order lifecycle status. The runner currently suspends on both;
no exception authorizes a blind retry. DELETE success is not terminal fill
or cancellation evidence; the order adapter must still observe status.

The live runtime wires an account-bound transport into the order factory and uses durable reservations and ownership reconciliation.

### Cooperative CLI task dispatch

```bash
tradeplans dashboard --interval 15
tradeplans strategy run plan.yaml --dashboard --dashboard-interval 15
```

The internal TaskGroup schedules finite updates using monotonic time. The
dashboard is a companion to strategy run and stops when the strategy ends.
There is no public group command. Standalone dashboard supports --once,
--include-ids, --technicals and --in-place. The companion uses append-only
output so it does not erase strategy logs. Ctrl-C or unhandled failures stop
the loop. HTTP remains synchronous.

### Diagnostic strategy run

`tradeplans strategy run plan.yaml [--interval 5] [--once]` loads a validated definition and schedules a diagnostic StrategyRunner through the same cooperative task group. LOG and ADVANCE execute locally, and rule eligibility persists for the current process only. On reaching a trade or cancel action, the runner suspends and returns an error without inventing a fill, advancing past the action, reserving an order, or activating an instance. Observations use read-only account/quote snapshots and zero attributed holdings for a fresh diagnostic instance. ADOPT establishes transient hypothetical ownership without a durable claim; single long standard equity option and equity account quantities are supported. Explicit `--submit` selects the separate durable live execution path. A diagnostic runner may display the account dashboard using `--dashboard`.

### Dry run and journal inspection

`tradeplans strategy run plan.yaml --dry-run` emits JSON lines through StdoutJournal. Each run starts with empty synthetic holdings, a unique instance ID and SHA-256 of the loaded YAML bytes. It uses live read-only quotes but never account holdings for strategy position references. Supported trades validate resolved Schwab payloads and assume immediate complete fills; no prices, liquidity, slippage, working orders or partial fills are simulated. CANCEL reports NO_TARGET. The journal is ephemeral and no real order IDs are generated. Plain strategy run retains its stop-at-trade diagnostic behavior. --dry-run and --submit are mutually exclusive; dashboard output is separate to preserve JSON lines.

`tradeplans db tail INSTANCE_ID -n 20 -f` reads committed SQLite events for one instance, using a read-only connection per poll and sequence cursors. Omit -f for a snapshot; use -n 0 -f for new events only. --source selects a database and --interval controls polling. No execution lock, migration or database creation is performed.

### Offline synthetic playback

`tradeplans strategy run plan.yaml --dry-run --data '{"xyz.bid":99,"xyz.ask":99.05}'`

`tradeplans strategy run plan.yaml --dry-run --data-file scenario.json.gz`

Inline data accepts a JSON object or array of objects. Files accept .json, .jsonl or .ndjson, with optional .gz suffix. JSON Lines files are streamed one snapshot at a time, including gzip files; ordinary JSON arrays are loaded in memory. Each flat snapshot contains finite numeric or boolean values keyed by reference name. Position references default to synthetic holdings; explicit position observations override the predicate snapshot only, never the simulated ownership ledger used for CLOSE. No live quote, account, credential or database access is required. Playback runs without polling sleeps, stops at terminal step or input exhaustion (or --once), and emits snapshot indices and a completion reason. Exhaustion does not imply completion of the strategy. Immediate assumed fills remain the simulation model; no resting limit orders or actual short-sale execution are tested.

Dry-run journal output defaults to indented JSON on an interactive terminal and compact JSON Lines when redirected or piped. Override with `--pretty` or `--jsonl`. The event schema is identical in either format.

### Simulation dashboard and journal files

`tradeplans strategy run plan.yaml --dry-run --data-file scenario.jsonl.gz --journal run.jsonl` writes a new compact JSONL journal instead of printing events. Existing files are never overwritten. Without --journal, stdout behavior is unchanged. --pretty is incompatible with a journal file.

`tradeplans dashboard --journal run.jsonl --in-place` follows the simulation journal without Schwab authentication; add --once for a final snapshot. `tradeplans strategy run plan.yaml --dry-run --data-file scenario.jsonl.gz --journal run.jsonl --dashboard` displays the same simplified dashboard in the running process. Offline playback stays unpaced, with periodic intermediate frames and a final frame. Synthetic quantities and assumed fills are shown, not account balances or real execution prices. The dashboard follows a single run and rejects sequence gaps or file replacement; a partial final line is deferred until complete.

### Persisted instance discovery

`tradeplans strategy run --list` lists durable SQLite instances. `tradeplans strategy run --list --plan plan.yaml` filters by the SHA-256 of the exact YAML bytes, or the recorded logical strategy ID when activation metadata is available. YAML remains the definition source of truth. Unfinished/unknown instances sort first, then newest journal activity within each group. A terminal step is recognized from activation terminal-step metadata or the exact matching YAML, and only when no incomplete rule, unresolved reservation, residual ownership or suspension exists; otherwise older records may be labeled unfinished. IDs display as unique prefixes (minimum eight characters), accepted by the read-only prefix resolver. Listing performs no broker calls or execution writes. Dry-run JSONL journals are not durable instances. Durable activation and clean-boundary resume are available with `--submit`; listing itself remains read-only.

### Conservative recovery (Python API)

StrategyRunnerStartup.start explicitly activates a new instance under an acquired SQLiteJournal session. resume restores a clean rule boundary or one linked unresolved trade with a matching active rule and canonical action path (`step/rule[0]/action[0]`). Inject a broker reconciler and an order restoration factory (SchwabOrder.restore with fresh transport and ownership dependencies). No reservation or submission is repeated. The first update polls the restored order without evaluating conditions; after terminal resolution it applies the pinned failure policy and permits only an empty remainder or a final ADVANCE. Other interrupted sequences and missing broker IDs fail closed. Polling remains synchronous. The CLI provides clean-boundary live resume and explicit terminal order reconciliation. No automatic order discovery or retry of ambiguous writes.

### Adopt existing holdings (read-only broker mode)

Use `tradeplans strategy run plan.yaml --submit --once` to create a durable instance and evaluate one update. Use `--submit --resume INSTANCE_ID` to resume a clean rule boundary. This mode installs the account-bound Schwab order builder. CLOSE requires an ONCE rule and SUSPEND failure policy. ADOPT requires an explicit positive quantity, ONCE entry rule and SUSPEND failure policy. Account position references use account.positions.ALIAS.quantity or is_flat; positions.ALIAS refers to attributed holdings. Adoption supports long equities and single long standard equity options. The journal commits POSITION_ADOPTED and ownership in one transaction, checks claims across all instances, and refuses unresolved reservations. Broker reads check account quantities and conflicting working orders within the available order history (364 days, reject capped results). Manual activity remains an external race and aggregate holdings cannot establish lot attribution. Do not trade manually in instruments under management. ADOPT itself performs no broker writes; subsequent CLOSE actions can submit real orders.

The adoption service uses account-bound GET requests, verifies exact declared symbols and signed quantities, rejects conflicting working orders (including child orders), and checks existing claims against available holdings. Its snapshot injects separate account and journal-owned quantities into the common evaluator. The current adapter parameter is named `simulated_positions` even when passed real journal-owned quantities; this is an implementation naming artifact, not synthetic ownership. The adoption service itself uses broker reads only. Use an isolated database for testing; release durable ownership with the abandonment procedure below.


### Cooperative live shutdown

In explicit `--submit` mode, SIGINT (Ctrl+C) and SIGTERM set a stop flag. The handler does no I/O and never raises inside a broker operation. The scheduler and runner stop starting new updates/actions when they observe the flag. An order checks it before reservation and at polling boundaries, never between reservation and the return of `submit()` (which commits ORDER_LINKED). A broker read already underway and its journal observation/terminal resolution finish before polling stops. No shutdown path cancels an order, liquidates a holding, invents a fill, or retries a broker write. Repeated signals remain cooperative; a forced process death or power loss can still leave an unlinked reservation.

At the safe boundary the live CLI records RUN_SHUTDOWN_REQUESTED and RUN_SHUTDOWN_COMPLETED, including the actual persisted pending broker ID, unresolved invocations and incomplete rule, then releases the SQLite execution lock. These events do not change suspension, rule eligibility, ownership or order resolution. An interrupted rule is not completed by assumption. A clean rule boundary can resume normally; linked pending orders and incomplete rules still require the existing recovery/review path. A signal during a terminal action may leave subsequent rule actions unexecuted. A signal during an external request does not shorten the configured HTTP timeout.


Diagnostic stdout journals default to indented JSON; use `--jsonl` for compact event output. Rule lifecycle events identify the rule in `data` (index, authored ID and name) and have no action path. Action-caused step advances and suspensions carry their invocation identity; activation and whole-rule events do not invent an action identity.

Diagnostic ADOPT uses the same account holdings and conflicting working-order checks as live adoption. Its attribution is in memory, published as a non-durable POSITION_ADOPTED event, and lost on exit. It does not inspect or reserve durable claims belonging to other instances, so success is not proof that live adoption will be authorized. The next observation reflects the transient quantity. Broker writes remain blocked.


### Abandon and adopt a new plan

Stop the current runner first, then run `tradeplans strategy abandon INSTANCE_ID --reason 'Replace plan'`. The ID may be a unique prefix. No YAML is required; the persisted definition hash and configured account identity bind the operation. Abandonment acquires the exclusive execution lock and refuses unresolved reservations (linked or unlinked). It atomically releases only that instance's ownership projection and appends `RUN_ABANDONED` with the released legs. Historical events, order links and fill evidence are preserved. The instance is permanently non-resumable and listed as Abandoned. Suspended instances without unresolved reservations can also be abandoned. No orders are canceled and no positions liquidated. After abandonment, a fresh strategy may adopt available holdings through normal account reconciliation. Abandonment is not an atomic transfer between instances; holdings may change before the new adoption.


### Explicit terminal order reconciliation

`tradeplans strategy reconcile INSTANCE_ID` retrieves only the already-linked broker order using the configured account and an exclusive execution session. It rejects unlinked, nonterminal or inconsistent evidence. A terminal response is validated against the immutable reservation, including cumulative fills and leg identity; the observation, fill projection and resolution commit atomically. The original wire snapshot is preserved. ETF instruments returned as `COLLECTIVE_INVESTMENT` with `type: EXCHANGE_TRADED_FUND` normalize to internal `EQUITY` keys for order matching, ownership, holdings and conflicting-order checks. No other collective investment is implicitly mapped. The command never submits or cancels orders and leaves the instance suspended, with incomplete rule history intact. Explicit abandonment can then release the reconciled ownership for a fresh plan to adopt. It is not a resume operation, and cannot resolve an unlinked or still-working order.


### Forced continuation after explicit reconciliation

`tradeplans strategy run --plan PATH --submit --resume INSTANCE_ID --force` authorizes continuation of a suspended instance only when the pinned active rule consists of optional leading LOG actions, a uniquely reserved and resolved FILLED trade, and final ADVANCE. The account and exact plan hash must match, no unresolved reservations may remain, and broker preflight must confirm ownership and absence of conflicting orders. RUN_RESUMED, STEP_ADVANCED, RULE_COMPLETED and clearing suspension commit atomically under the existing execution lock. The runner then rehydrates normally at the destination step; neither the trade nor preceding LOG actions are replayed. No arbitrary suspension override, unlinked-order recovery, or failed-order continuation is provided. A subsequent ordinary resume can recover the committed transition if startup is interrupted.
