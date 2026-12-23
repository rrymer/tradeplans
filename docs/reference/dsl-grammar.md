# TradePlan YAML language

[TradePlan definitions and usage](../tradeplan-loading.md) documents the supported YAML structure, expressions, rules, repeat policies, actions, order types and position declarations, with complete examples.

Use `tradeplans strategy init example.yaml` to generate a validated template and `tradeplans positions add --plan example.yaml` to validate a definition. The Python entry point is `tradeplans.get_loader(path).load()`. See [execution](../execution.md) for diagnostic, simulation and live modes.
