"""Credential-free Strategy -> Step -> Rule -> Action loader regression tests."""
import tempfile
import unittest
from pathlib import Path

from tradeplans.strategy import Strategy, get_loader
from tradeplans.strategy.core import Advance, DocumentLoader
from tradeplans.strategy.loader import DocumentLoadError, YamlDocumentLoader
from tradeplans.strategy.semantics import TradePlanSemanticError


VALID = """
strategy:
  id: demo
  name: xyz_short
  version: 1
  streams:
    xyz: {source: 'SCHWAB:XYZ', timeframe: quote}
  positions:
    short_xyz: {type: EQUITY, symbol: XYZ}
  entry: enter
  steps:
    manage:
      destination: done
      rules:
        - id: 10
          name: flat
          repeat: ONCE
          when: {ref: positions.short_xyz.is_flat}
          actions: [{action: ADVANCE}]
        - id: 20
          name: profit
          repeat: ONCE
          when: {op: '<=', args: [{ref: xyz.ask}, 80]}
          actions:
            - {action: CLOSE, target: short_xyz,
               order: {type: MARKET, tif: DAY}}
    done:
      rules: []
    enter:
      destination: manage
      rules:
        - repeat: ONCE
          when: {op: '<', args: [{ref: positions.short_xyz.quantity}, 0]}
          actions: [{action: ADVANCE}]
        - repeat: ONCE
          when: {op: '<=', args: [{ref: xyz.bid}, 100]}
          actions:
            - {action: SELL, target: short_xyz, sizing: 100,
               order: {type: MARKET, tif: DAY}}
"""


class LoaderTests(unittest.TestCase):
    def setUp(self):
        self.loader = YamlDocumentLoader()

    def test_loader_returns_nested_strategy(self):
        self.assertIsInstance(self.loader, DocumentLoader)
        strategy = self.loader.load(VALID)
        self.assertIsInstance(strategy, Strategy)
        self.assertEqual(strategy.name, "xyz_short")
        self.assertEqual(strategy.entry.key, "enter")
        self.assertIs(strategy.entry, strategy.steps["enter"])
        self.assertEqual(list(strategy.steps), ["manage", "done", "enter"])
        self.assertEqual(len(strategy.steps["manage"].rules), 2)
        self.assertIsInstance(strategy.steps["manage"].rules[0].actions[0], Advance)

    def test_schema_and_topology_errors(self):
        invalid = (
            VALID.replace("destination: done", "destination: missing"),
            VALID.replace("entry: enter", "entry: unknown"),
            VALID.replace("    done:\n      rules: []",
                          "    done:\n      destination: manage\n      rules: []"),
            VALID.replace("action: SELL", "action: MAGIC"),
            VALID.replace("sizing: 100", "sizing: -1"),
            VALID.replace("target: short_xyz", "target: ghost"),
            VALID.replace("positions.short_xyz.is_flat", "positions.ghost.is_flat"),
            VALID.replace("{action: ADVANCE}", "{action: ADVANCE, name: go}"),
        )
        for source in invalid:
            with self.subTest(source=source), self.assertRaises(TradePlanSemanticError):
                self.loader.load(source)

    def test_removed_graph_must_not_be_silently_loaded(self):
        with self.assertRaisesRegex(TradePlanSemanticError, "Legacy plan.blocks"):
            self.loader.load("strategy: {name: old}\nplan: {entry: a, blocks: {}}\n")

    def test_unsafe_yaml_and_invalid_documents(self):
        for source in (
            "", "null", "[]", "x: 1\n---\ny: 2",
            "payload: !!python/object/apply:os.system ['echo unsafe']",
            "x: .nan", "x: 2026-11-27", "3: value",
            "recursive: &r [*r]", "bad: [1",
            VALID + "\nstrategy: {}\n",
        ):
            with self.subTest(source=source), self.assertRaises(DocumentLoadError):
                self.loader.load(source)

    def test_bounded_resources(self):
        for config in ({"max_bytes": 8}, {"max_nodes": 3}, {"max_depth": 2}):
            with self.subTest(config=config), self.assertRaises(DocumentLoadError):
                YamlDocumentLoader(**config).load(VALID)
        with self.assertRaises(TypeError):
            self.loader.load(b"not text")
        with self.assertRaises(ValueError):
            YamlDocumentLoader(max_nodes=True)

    def test_file_loading_and_format_override(self):
        with tempfile.TemporaryDirectory() as folder:
            for ext in (".yaml", ".yml", ".YAML"):
                path = Path(folder) / ("plan" + ext)
                path.write_text(VALID, encoding="utf-8")
                loaded = get_loader(path).load()
                self.assertIsInstance(loaded, Strategy)
                self.assertEqual(loaded.entry.key, "enter")
            path = Path(folder) / "plan.custom"
            path.write_text(VALID, encoding="utf-8")
            self.assertEqual(get_loader(path, loader="yaml").load().id, "demo")

    def test_custom_loader_receives_text(self):
        class Stub(DocumentLoader):
            def load(self, source):
                self.source = source
                return YamlDocumentLoader().load(source)
        stub = Stub()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "plan.custom"
            for newline in ("\n", "\r\n"):
                with self.subTest(newline=newline):
                    source = VALID.replace("\n", newline)
                    path.write_bytes(source.encode("utf-8"))
                    result = get_loader(path, loader=stub).load()
                    self.assertEqual(result.id, "demo")
                    self.assertEqual(stub.source, source)

    def test_file_errors(self):
        with self.assertRaises(FileNotFoundError):
            get_loader("not-there.yaml").load()
        with self.assertRaises(ValueError):
            get_loader("wrong.json")
        with self.assertRaises(TypeError):
            get_loader("x.yaml", loader=object())


if __name__ == "__main__":
    unittest.main()
