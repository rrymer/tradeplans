# Order entry architecture

Strategy definitions compile into immutable steps, rules and actions. StrategyRunner evaluates rules and routes trade actions to the configured order factory.

```mermaid
flowchart TD
    S[Strategy] --> T[StrategyStep]
    T --> R[Rule]
    R --> A[Action]
    A --> U[StrategyRunner]
    U --> O[Order]
    O --> B[SchwabOrder]
    B --> H[SchwabHTTPTransport]
    H --> W[Schwab]
    B --> J[SQLiteJournal]
```

`OrderInstruction` describes the broker-neutral order. The Schwab adapter resolves the instruction into a broker request, reserves the invocation in the journal, submits it, links the returned order ID and records order observations and fills. The journal owns local attribution and Schwab owns actual account and order state.

See [strategy definitions](tradeplan-loading.md) for YAML order clauses and [execution and recovery](execution.md) for the lifecycle and failure handling.
