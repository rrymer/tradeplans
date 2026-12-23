# TradePlan definitions and usage

A YAML TradePlan compiles to an immutable Strategy. The same loader serves the CLI, MCP and Python API.

## Definition structure

The top-level `strategy` contains an ID, name, named streams, declared positions, entry step and named steps. Each nonterminal step declares a destination and ordered rules. Each rule contains a Boolean `when` expression, a repeat policy and an ordered action list. A step without a destination is terminal. The loader validates references and graph structure.

| Repeat | Eligibility |
| --- | --- |
| ONCE | Disarms after its first invocation. |
| ON_FALSE | Rearms after a subsequent false observation. |
| ALWAYS | Eligible on each resolved evaluation pass. |

The runner selects the first eligible true rule. Only the argument-free ADVANCE action, last in a rule, follows the destination. Actions use `on_failure: suspend` (default) or `accept` for resolved failures; unresolved broker effects suspend execution.

Expressions use literals, `{ref: path}` references and `{op: operator, args: [...]}` operations. `{op: "*"}` is an unconditional predicate. Quote streams use `source: SCHWAB:<symbol>` and `timeframe: quote`.

For execution modes, persistence and recovery, see [execution](execution.md).

## Current implementation and usage

### Example `myplan.yaml`

This is a complete, equity-only example of the supported YAML subset:

```yaml
strategy:
  id: example
  name: example_workflow
  streams:
    spy: {source: "SCHWAB:SPY", timeframe: quote}
  version: 1
  positions:
    spy: {type: EQUITY, symbol: SPY}
  entry: open
  steps:
    open:
      destination: close
      rules:
        - repeat: ONCE
          when: {ref: positions.spy.is_flat}
          actions:
            - action: BUY
              target: spy
              sizing: 1
              on_failure: suspend
              order: {type: MARKET, tif: DAY}
            - {action: ADVANCE}
    close:
      destination: done
      rules:
        - repeat: ONCE
          when: {op: ">", args: [{ref: positions.spy.quantity}, 0]}
          actions:
            - action: CLOSE
              target: spy
              on_failure: suspend
              order: {type: MARKET, tif: DAY}
            - {action: ADVANCE}
    done:
      rules: []
```

Every rule requires `when` and an explicit `repeat`. Use
`when: {op: "*"}` for an unconditional predicate; the two-operand form of
`*` remains multiplication. Only the argument-free `ADVANCE` action changes
the active step, following its declared destination. A step without a
destination is terminal. Use diagnostic mode or dry-run mode to test this example before live submission.

Invalid YAML raises `DocumentLoadError`; semantic validation rejects
unsupported forms and invalid graph structure. Unreadable or missing files
raise normal filesystem exceptions. File contents are never executed as
Python code.

### Read-only WHEN monitoring

```bash
schwab monitor plan --plan ./myplan.yaml --once
schwab monitor plan --plan ./myplan.yaml --interval 5
schwab monitor plan --plan ./myplan.yaml --step close --once
```

The command polls the selected named step (entry by default) and prints an
observation (`triggered`, `action`, and `next_step`). It never executes,
advances, or persists the workflow. Conditions must evaluate to a Boolean;
missing or invalid inputs are errors, not false confirmations.

The current read-only snapshot supports `strategy.streams.<alias>` with
`source: SCHWAB:<ticker>` and `timeframe: quote`, exposing
`<alias>.close`, `<alias>.bid`, and `<alias>.ask`. Equity positions expose
`positions.<alias>.quantity` and `positions.<alias>.is_flat` from the single
account snapshot. These are account-level observations, not reconciled
strategy-owned exposure. Option position observations, other stream
timeframes, and `BACKTEST:` sources are not supported by this live preview.
The adapter does not establish exchange timestamp freshness; do not use it
as live execution authorization. Offline evaluation accepts explicitly
supplied context mappings.

### Actions and order definitions

The immutable definitions live in `core.py`: abstract `Action`, ordinary
`NamedAction`, abstract `Trade` with `Buy`, `Sell`, `Open`, and `Close`,
plus `Cancel`, `Adopt`, `Log`, and argument-free `Advance`.
`ExpressionCompiler`, `ActionCompiler`, and `StrategyCompiler` in
`semantics.py` compile expressions, actions, and the strategy hierarchy.
Compilation does not submit orders.

For example, the following rule uses a limit order and explicitly accepts
a resolved failure so it can rearm after a later false observation:

```yaml
rules:
  - repeat: ON_FALSE
    when: {op: "<=", args: [{ref: spy.ask}, 590]}
    actions:
      - action: BUY
        target: spy
        sizing: 1
        on_failure: accept
        order:
          type: LIMIT
          limit_price: {ref: spy.ask}
          tif: DAY
```

This fragment assumes a declared equity position named `spy` and a quote
stream with the same alias. Entry sizing is a positive integer;
`CLOSE` uses optional integer `quantity` instead. Order types accepted by the
definition compiler are `MARKET`, `LIMIT`, `STOP`, and `STOP_LIMIT`.
Limit and stop prices are expressions, required only for their corresponding
order types. The definition accepts `DAY`, `GTC`, `IOC`, and `FOK`;
the current Schwab adapter implements only DAY and GTC. Multi-leg orders
currently require a limit and an explicit `price_effect: CREDIT` or
`DEBIT`. Definition validity does not guarantee broker capability.


The current Schwab equity adapter maps BUY and SELL to their respective
broker instructions. CLOSE must resolve strategy-owned quantity before
choosing its broker instruction. Do not infer ownership from account totals.

Instrument identity is modeled explicitly: `Symbol(Reference)` has `Equity`
and `Option` subclasses. `Option` retains required immutable contract terms:
underlying symbol, timezone-aware expiration, decimal strike and multiplier,
put/call right, settlement and exercise conventions. `dte(as_of)` computes
fractional calendar days without accessing a clock or market feed.

Option legs are declared on the position, not the action. Each leg has a
symbol, direction, and optional positive integer ratio. An injected
`ContractResolver` supplies the contract metadata and validates the encoded
expiration, strike, and right. Unknown symbols, mismatches, or a missing
resolver fail closed. Adoption mode injects the Schwab chain resolver for standard American-style physically settled equity options; other loaders still require explicit resolver injection.

For example, the following fragments define an options position and open it
as one composite order, not independent leg submissions:

```yaml
positions:
  credit_spread:
    type: OPTIONS
    legs:
      - {side: SELL, symbol: "SPXW  261218P06000000", ratio: 1}
      - {side: BUY, symbol: "SPXW  261218P05950000", ratio: 1}
```

```yaml
actions:
  - action: OPEN
    target: credit_spread
    sizing: 1
    on_failure: suspend
    order: {type: LIMIT, tif: GTC, limit_price: 10, price_effect: CREDIT}
```

For an offline test or notebook, define each option with full contract
metadata and inject a lookup that returns the matching `Option`. The timestamp
and convention values below are **illustrative fixture values**, not verified
Schwab contract metadata. For live trading, replace them with authoritative
contract terms.

```python
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from tradeplans.strategy import get_loader
from tradeplans.strategy.contracts import Option, Symbol
from tradeplans.strategy.resolver import ContractResolver

expiry = datetime(2026, 12, 18, 21, 0, tzinfo=timezone.utc)
underlying = Symbol("SPX")

metadata = {
    "SPXW  261218P06000000": Option(
        name="SPXW  261218P06000000",
        underlying=underlying,
        expiration=expiry,
        strike=Decimal("6000"),
        right=Option.Right.PUT,
        multiplier=Decimal("100"),
        settlement_type=Option.Settlement.CASH,
        exercise_type=Option.Exercise.EUROPEAN,
    ),
    "SPXW  261218P05950000": Option(
        name="SPXW  261218P05950000",
        underlying=underlying,
        expiration=expiry,
        strike=Decimal("5950"),
        right=Option.Right.PUT,
        multiplier=Decimal("100"),
        settlement_type=Option.Settlement.CASH,
        exercise_type=Option.Exercise.EUROPEAN,
    ),
}

resolver = ContractResolver(metadata.get)
strategy = get_loader(Path("spx_put_credit.yaml"), resolver=resolver).load()

print(strategy.name)
print([leg.contract.strike for leg in strategy.positions["credit_spread"].legs])
# [Decimal('6000'), Decimal('5950')]
```

The YAML file must define `strategy.positions.credit_spread` with the same
two option symbols, as shown in the multileg example above. You can also
load already-read YAML **text** directly:

```python
from tradeplans.strategy.loader import YamlDocumentLoader

strategy = YamlDocumentLoader(resolver=resolver).load(yaml_text)
```

This deliberately does **not** infer SPX contract conventions from the root,
use market quotes, or contact Schwab. The default loader rejects OPTIONS declarations if no resolver is injected. Adoption mode explicitly supplies the restricted Schwab metadata provider.

The monitor is read-only. Use `strategy run --submit` for durable live execution with account reconciliation.

### Loading a TradePlan from a notebook

The public entry point is `get_loader(path).load()`. It returns a validated
`Strategy` object, **not** a YAML mapping, and it never submits orders.
For equity-only plans, no contract resolver is needed; for options, use the
fully defined `metadata` and `resolver` above.

```python
from pathlib import Path
from tradeplans.strategy import get_loader, Strategy

strategy: Strategy = get_loader("myplan.yaml").load()
# or
strategy = get_loader(Path("myplan.yml")).load()

print(strategy.id)
print(strategy.name)
print(list(strategy.steps))
```

`get_loader()` selects `YamlDocumentLoader` for `.yaml` and `.yml`
case-insensitively. Override automatic selection when the extension is unusual:

```python
from tradeplans.strategy import YamlDocumentLoader, get_loader

plan = get_loader("myplan.plan", loader="yaml").load()
plan = get_loader("myplan.plan", loader=YamlDocumentLoader).load()
plan = get_loader(
    "myplan.plan",
    loader=YamlDocumentLoader(max_bytes=256_000),
).load()
```

A `DocumentLoader` subclass can also be supplied as an explicit override.
The factory binds a filesystem path to that loader without opening the file.
Calling `.load()` opens and reads the file as bounded UTF-8 text and delegates
to the supplied `DocumentLoader`.

For cases involving YAML **source text** already in memory, retain the
lower-level interface:

```python
plan = YamlDocumentLoader().load(yaml_text)
```


### Adopt an existing position

`ADOPT` is an ordinary named action, not a trade. It requires a declared target, positive integer quantity or quantity expression, an ONCE rule in the entry step, and the default SUSPEND failure policy. It accepts optional id/name but no order, sizing or price fields. Supported positions are long equities and single long standard American-style physically settled equity options (ratio 1). Account references resolve exact symbols, not underlying tickers or inferred spread structures.

| Reference | Meaning in adoption mode |
| --- | --- |
| `account.positions.long_call.quantity` | Signed matching broker account quantity |
| `account.positions.long_call.is_flat` | Matching account quantity equals zero |
| `positions.long_call.quantity` | This instance's attributed quantity |
| `positions.long_call.is_flat` | This instance has no attributed quantity |

The account namespace is supplied by the adoption runtime, not by ordinary preview or live-quote dry run. Offline synthetic contexts may supply explicit values, but ADOPT itself requires the durable service and is not simulated.

Complete illustrative plan (replace the example symbol and prices with the actual position; these are not trading recommendations):

```yaml
strategy:
  id: manage_existing_call
  name: Manage existing call
  version: 1
  streams:
    call: {source: "SCHWAB:IBIT  270115C00035000", timeframe: quote}
  positions:
    long_call:
      type: OPTIONS
      legs:
        - {symbol: "IBIT  270115C00035000", side: BUY, ratio: 1}
  entry: enter
  steps:
    enter:
      destination: manage
      rules:
        - name: adopt_call
          repeat: ONCE
          when: {op: ">=", args: [{ref: account.positions.long_call.quantity}, 1]}
          actions:
            - {action: ADOPT, target: long_call, quantity: 1}
            - {action: ADVANCE}
    manage:
      destination: done
      rules:
        - name: stop_loss
          repeat: ONCE
          when: {op: "<=", args: [{ref: call.bid}, 0.50]}
          actions:
            - {action: CLOSE, target: long_call, order: {type: MARKET, tif: DAY}}
            - {action: ADVANCE}
        - name: take_profit
          repeat: ONCE
          when: {op: ">=", args: [{ref: call.bid}, 2.00]}
          actions:
            - {action: CLOSE, target: long_call, order: {type: LIMIT, tif: GTC, limit_price: 2.00}}
            - {action: ADVANCE}
    done:
      rules: []
```

Run only the entry update with `tradeplans strategy run plan.yaml --submit --once`. This reads broker holdings, checks outstanding orders and all existing local claims, records POSITION_ADOPTED and advances. Account exposure is unchanged. A second invocation without resume creates a different instance; it cannot claim already allocated contracts. To inspect or resume, use `tradeplans strategy run --list --plan plan.yaml` and `tradeplans strategy run plan.yaml --submit --resume INSTANCE_ID --once`.

The CLOSE rules above can submit real orders under --submit. Live CLOSE requires ONCE and SUSPEND; use diagnostic or dry-run mode for non-live testing. A missing quote, contract metadata discrepancy, external holdings mismatch or conflicting order prevents safe continuation. The contract resolver uses exact chain metadata and rejects unsupported or missing terms. Manual trades can race account reads; local allocation is not tax-lot attribution or a broker-side lock. Use `strategy abandon INSTANCE_ID` to release local ownership without closing broker holdings. Test with an isolated database before claiming real holdings.


### Target quantity and dynamic sizing

Declare a scalar parameter under `strategy.parameters`. Conditions, order prices, ADOPT quantity, OPEN/BUY/SELL sizing and CLOSE quantity may reference it. Existing integer quantity syntax is unchanged. Arithmetic uses the same pure expression evaluator as predicates, including binary MIN and MAX. Quantity results must be positive, finite, integral and within signed int64 range. Parameter values come from the pinned definition and cannot be overwritten by observation inputs. The resolved order quantity is frozen in the reserved payload; recovery never recomputes it.

For a declared single long option position `long_put` and option quote stream `put`, the following entry fragment adopts up to the target and opens only the remainder. Place parameters inside strategy, and enter inside steps.

```yaml
parameters:
  target_quantity: 4
```

```yaml
enter:
  destination: manage
  rules:
    - name: filled
      repeat: ONCE
      when: {op: ">=", args: [{ref: positions.long_put.quantity}, {ref: parameters.target_quantity}]}
      actions:
        - {action: ADVANCE}
    - name: adopt_put
      repeat: ONCE
      when: {op: ">", args: [{ref: account.positions.long_put.quantity}, 0]}
      actions:
        - action: ADOPT
          target: long_put
          quantity:
            op: MIN
            args:
              - ref: account.positions.long_put.quantity
              - ref: parameters.target_quantity
    - name: open_remaining
      repeat: ONCE
      when: {op: "<", args: [{ref: positions.long_put.quantity}, {ref: parameters.target_quantity}]}
      actions:
        - action: OPEN
          target: long_put
          sizing:
            op: "-"
            args:
              - ref: parameters.target_quantity
              - ref: positions.long_put.quantity
          order:
            type: LIMIT
            tif: GTC
            limit_price: {ref: put.ask}
```

Assumes a new instance and unallocated existing contracts. If holdings are already claimed, adoption fails closed. The reservation journal permits an OPEN into a matching owned option leg set with the same directions and proportional quantities; repeated action paths remain blocked. Live OPEN uses the same durable reservation and account reconciliation as other trade actions. A partial terminal fill requires operator review, not automatic replenishment. 

### Position-scoped parameters

Both EQUITY and OPTIONS declarations accept an optional immutable `parameters` mapping. Position parameters require nonempty undotted names and scalar string, boolean or finite numeric values. Strategy-level parameters retain their existing syntax. Explicit scope is required; there is no inheritance, shadowing or target-dependent shorthand.

```yaml
parameters:
  max_exposure: 2000
positions:
  long_put:
    type: OPTIONS
    parameters: {target_quantity: 4, stop_loss: 0.50}
    legs:
      - {symbol: "IBIT  261231P00025000", side: BUY, ratio: 1}
  long_call:
    type: OPTIONS
    parameters: {target_quantity: 2, stop_loss: 1.00}
    legs:
      - {symbol: "IBIT  261231C00035000", side: BUY, ratio: 1}
```

These are fragments inside strategy, with illustrative symbols and values. Use `parameters.max_exposure` for a global parameter, `positions.long_put.parameters.target_quantity` for the put's configured quantity, and `positions.long_put.quantity` for its observed owned quantity. All existing expression sites, including conditions, adoption quantities, trade sizing and order prices, can reference the explicit parameter path. For example:

```yaml
sizing:
  op: "-"
  args:
    - ref: positions.long_put.parameters.target_quantity
    - ref: positions.long_put.quantity
```

Unknown references fail at load time. Parameter values are definition-owned and override any identically named observation keys; the exact YAML hash pins their values during durable recovery. Editing a parameter changes that hash and prevents resume of the old instance. Parameters express intent, not independently enforced trading limits. Live submission is still disabled.

### Named option legs and structured option identifiers

Leg names are optional, unique within the position and cannot contain dots. An unnamed leg remains valid, but a leg with parameters must have a name. Parameters are immutable finite scalar values, with no inheritance or implicit lookup. References use `positions.<alias>.legs.<name>.parameters.<key>` in any supported expression. Execution targets remain position aliases; naming a leg does not authorize leg-specific orders or add leg-specific market observations.

Either declare the exact symbol, or declare the four structured fields below. Do not mix the forms. Quote expiration dates to keep YAML values as strings. The optional `root` distinguishes an OCC contract root from its underlying (for example SPXW versus SPX); when omitted, the underlying is used as the root. Strike is a positive exact decimal with at most three fractional places; no rounding. The resulting canonical symbol still requires an injected metadata resolver, which validates the encoded right, strike and expiration and the declared underlying. The restricted live Schwab provider currently supports standard physically settled American equity options only; index examples require suitable injected metadata.

```yaml
positions:
  long_put:
    type: OPTIONS
    parameters: {target_quantity: 4}
    legs:
      - name: put
        underlying: IBIT
        right: PUT
        strike: 25
        expiration: "2026-12-31"
        side: BUY
        ratio: 1
        parameters: {stop_loss: 0.50}
```

This constructs the identifier `IBIT  261231P00025000`. It does not infer multiplier, settlement or exercise convention. Use `positions.long_put.legs.put.parameters.stop_loss` in conditions or order price expressions. The Python helpers `compose_option_symbol(root, right, strike, expiration)` and `decompose_option_symbol(symbol)` are available in `tradeplans.strategy.resolver`. Decomposition returns (root, right, Decimal strike, date expiration), not authoritative underlying or other contract metadata. An option root is not necessarily its underlying ticker. Exact provider resolution remains mandatory.
