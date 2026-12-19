"""Static checks over complete strategies, independent of broker state."""
from tradeplans.strategy.contracts import Literal, Operation, Reference
from tradeplans.strategy.core import EquityPosition, Strategy, Trade
from tradeplans.strategy.resolver import ContractResolutionError, decompose_option_symbol
from tradeplans.strategy.evaluator import _ARITHMETIC, _COMPARE


_QUOTE_FIELDS = ("close", "bid", "ask", "mark")


def _scalar(value):
    return {int: "number", float: "number", bool: "boolean", str: "string"}.get(type(value))


def _references(plan):
    types = {key: _scalar(value) for key, value in plan.parameter_context().items()
             if not key.startswith("parameters.") or key.count(".") == 1}
    for alias in plan.positions:
        for prefix in ("positions", "account.positions"):
            types[f"{prefix}.{alias}.quantity"] = "number"
            types[f"{prefix}.{alias}.is_flat"] = "boolean"
        for field in ("market_value", "pnl"):
            types[f"positions.{alias}.{field}"] = "number"
    for stream in plan.streams:
        for field in _QUOTE_FIELDS:
            types[f"{stream.alias}.{field}"] = "number"
    return types


def _expect(expr, actual, expected, path):
    if actual == expected:
        return
    hint = ""
    if isinstance(expr, Literal) and actual == "string" and "." in expr.value:
        hint = f"; did you mean {{ref: {expr.value}}}?"
    raise ValueError(f"{path}: expected {expected}, got {actual}{hint}")


def _infer(expr, types, path):
    if isinstance(expr, Reference):
        kind = types.get(expr.name)
        if not kind:
            label = "position " if expr.name.startswith("positions.") else ""
            raise ValueError(f"{path}: unknown {label}reference {expr.name!r} or non-scalar value")
        return kind
    if isinstance(expr, Literal):
        return _scalar(expr.value) or "null"
    if not isinstance(expr, Operation):
        raise ValueError(f"{path}: unsupported expression")
    op, args = expr.name.upper(), expr.operands
    if op == "*" and not args:
        return "boolean"
    arity = 1 if op == "NOT" else 2
    if len(args) != arity:
        raise ValueError(f"{path}: {op} requires {arity} operands")
    paths = [f"{path}.args[{i}]" for i in range(arity)]
    kinds = [_infer(arg, types, p) for arg, p in zip(args, paths)]
    if op in _COMPARE:
        allowed = {"number", "string"}
        if op in ("=", "==", "!="):
            allowed.add("boolean")
        if kinds[0] not in allowed:
            raise ValueError(f"{paths[0]}: {op} expected {' or '.join(sorted(allowed))}, got {kinds[0]}")
        # Highlight a bare path even when it appears on the left.
        i = 0 if kinds[0] == "string" and isinstance(args[0], Literal) else 1
        _expect(args[i], kinds[i], kinds[1-i], paths[i])
        return "boolean"
    if op not in _ARITHMETIC and op not in ("AND", "OR", "NOT"):
        raise ValueError(f"{path}: unsupported operator {op}")
    expected = "number" if op in _ARITHMETIC else "boolean"
    for arg, kind, p in zip(args, kinds, paths):
        _expect(arg, kind, expected, p)
    return expected


def _identity(symbol):
    """Normalize OCC root padding without losing the contract series."""
    try:
        return decompose_option_symbol(symbol)
    except ContractResolutionError:
        return symbol


def _instruments(position):
    if isinstance(position, EquityPosition):
        yield position.alias, position.symbol.name.upper()
    else:
        for i, leg in enumerate(position.legs):
            yield f"{position.alias}.legs[{leg.name or i}]", leg.contract.name.upper()


def validate_semantics(plan: Strategy) -> list[str]:
    errors = []
    types = _references(plan)
    instruments = {alias: list(_instruments(pos)) for alias, pos in plan.positions.items()}
    streams = {s.alias: s.source.partition(":")[-1].upper() for s in plan.streams}
    quotes = {s.alias: streams[s.alias] for s in plan.streams if s.timeframe.lower() == "quote"}
    covered = {_identity(symbol) for symbol in quotes.values()}
    for legs in instruments.values():
        for label, symbol in legs:
            if _identity(symbol) not in covered:
                errors.append(f"{label}: missing quote stream for {symbol!r}; declared streams: {streams}")

    def check(expr, expected, path):
        try:
            _expect(expr, _infer(expr, types, path), expected, path)
        except ValueError as exc:
            errors.append(str(exc))

    for step in plan.steps.values():
        for index, rule in enumerate(step.rules):
            base = f"{step.key}.rule[{index}] (name={rule.name}, id={rule.id})"
            check(rule.condition, "boolean", f"{base}.when")
            for i, action in enumerate(rule.actions):
                path = f"{base}.actions[{i}]"
                for field in ("quantity", "sizing"):
                    value = getattr(action, field, None)
                    if value is not None and type(value) is not int:
                        check(value, "number", f"{path}.{field}")
                if not isinstance(action, Trade):
                    continue
                legs = instruments.get(action.target, [])
                for field in ("limit_price", "stop_price"):
                    price = getattr(action.order, field)
                    if price is None:
                        continue
                    location = f"{path}.order.{field}"
                    check(price, "number", location)
                    if isinstance(price, Reference) and len(legs) == 1:
                        alias, _, attr = price.name.rpartition(".")
                        if alias in streams and attr in _QUOTE_FIELDS:
                            label, expected = legs[0]
                            if alias not in quotes or _identity(quotes[alias]) != _identity(expected):
                                errors.append(f"{location}: {label} expected quote {expected!r}, "
                                              f"stream {alias!r} supplies {streams[alias]!r}")
    return errors
