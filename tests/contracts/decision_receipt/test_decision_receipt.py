"""Offline contract tests for decision-receipt/v1 and correlation E.

Run from the repository root: `python3 -B -m unittest discover -s tests`.
Standard library only; jsonschema cross-checks are skipped when unavailable.
"""

import hashlib
import io
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
for path in (str(ROOT), str(HERE)):
    if path not in sys.path:
        sys.path.insert(0, path)

import validator as V  # noqa: E402

FIXTURES = V.RECEIPT_DIR / "fixtures"
MANIFEST = V.RECEIPT_DIR / "manifest.json"

try:  # optional cross-check with a real Draft 2020-12 implementation
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource
except ImportError:  # pragma: no cover - environment dependent
    Draft202012Validator = None


def load_index():
    return json.loads((FIXTURES / "index.json").read_text(encoding="utf-8"))


def jsonschema_validator():
    common = V.load_json(V.COMMON)
    receipt = V.load_json(V.RECEIPT_SCHEMA)
    registry = Registry().with_resource(common["$id"], Resource.from_contents(common))
    return Draft202012Validator(receipt, registry=registry)


class SchemaTests(unittest.TestCase):
    def test_closed_objects(self):
        receipt = V.load_json(V.RECEIPT_SCHEMA)
        common = V.load_json(V.COMMON)
        for schema in (receipt, common):
            self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
            self.assertIs(schema["additionalProperties"], False)
        defs = receipt["$defs"]
        for name in ("decision", "binding", "refusal", "recommendation", "admission"):
            self.assertIs(defs[name]["additionalProperties"], False, name)
        for name in ("correlation", "provenance"):
            self.assertIs(common["$defs"][name]["additionalProperties"], False, name)

    def test_e_fields_shared(self):
        common = V.load_json(V.COMMON)
        receipt = V.load_json(V.RECEIPT_SCHEMA)
        shared = sorted(common["required"])
        self.assertEqual(shared, sorted(set(shared) & set(receipt["required"])))
        self.assertEqual(receipt["properties"]["contract"], {"const": "decision-receipt/v1"})
        for name in shared:
            if name != "contract":
                self.assertIn("correlation-v1.schema.json", json.dumps(receipt["properties"][name]), name)

    def test_draft202012_meta_schema(self):
        if Draft202012Validator is None:
            self.skipTest("jsonschema not installed")
        for path in (V.COMMON, V.RECEIPT_SCHEMA):
            Draft202012Validator.check_schema(V.load_json(path))

    def test_execution_gate_is_structural(self):
        decision = V.load_json(V.RECEIPT_SCHEMA)["$defs"]["decision"]
        self.assertEqual(decision["properties"]["execution_allowed"], {"type": "boolean"})
        gate = decision["allOf"][0]
        self.assertEqual(gate["if"]["properties"]["execution_allowed"], {"const": True})
        self.assertEqual(gate["then"]["properties"]["binding"], {"$ref": "#/$defs/binding"})


class FixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.index = load_index()
        cls.validator = V.receipt_validator()

    def context_for(self, case):
        context = dict(self.index["context"])
        context.update(case.get("context", {}))
        return context

    def test_expected_codes(self):
        for case in self.index["cases"]:
            with self.subTest(case=case["file"]):
                receipt = V.load_json(FIXTURES / case["file"])
                self.assertEqual(V.verify(receipt, self.context_for(case), self.validator), case["expect"])

    def test_coverage(self):
        expects = {case["expect"] for case in self.index["cases"]}
        required = {
            "accept", "cross_task", "out_of_order", "replay", "expired", "revoked",
            "unknown_version", "broken_chain", "broker_spoof", "unknown_field", "privacy_leak",
        }
        self.assertLessEqual(required, expects)
        self.assertGreaterEqual(sum(1 for c in self.index["cases"] if c["expect"] == "accept"), 2)
        self.assertGreaterEqual(sum(1 for c in self.index["cases"] if c["expect"] != "accept"), 8)

    def test_receipt_ids_unique(self):
        ids = [V.load_json(FIXTURES / c["file"])["receipt_id"] for c in self.index["cases"]]
        self.assertEqual(len(ids), len(set(ids)))
        replay = next(c for c in self.index["cases"] if c["expect"] == "replay")
        receipt = V.load_json(FIXTURES / replay["file"])
        self.assertIn(receipt["receipt_id"], self.index["context"]["seen_receipt_ids"])

    def test_no_leaks_in_fixtures(self):
        for case in self.index["cases"]:
            receipt = V.load_json(FIXTURES / case["file"])
            if case["expect"] != "privacy_leak":
                with self.subTest(case=case["file"]):
                    self.assertEqual(V.privacy_violations(receipt), [])

    def test_jsonschema_agrees(self):
        if Draft202012Validator is None:
            self.skipTest("jsonschema not installed")
        js = jsonschema_validator()
        structural = {"schema", "unknown_field", "privacy_leak", "unknown_version"}
        for case in self.index["cases"]:
            with self.subTest(case=case["file"]):
                receipt = V.load_json(FIXTURES / case["file"])
                valid = js.is_valid(receipt)
                self.assertEqual(valid, case["expect"] not in structural)


class ManifestTests(unittest.TestCase):
    def test_digests(self):
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        self.assertEqual(manifest["algorithm"], "sha256")
        for entry in manifest["files"]:
            with self.subTest(path=entry["path"]):
                data = (ROOT / entry["path"]).read_bytes()
                self.assertEqual("sha256:" + hashlib.sha256(data).hexdigest(), entry["sha256"])

    def test_complete(self):
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        listed = {entry["path"] for entry in manifest["files"]}
        expected = {
            str(p.relative_to(ROOT))
            for p in [V.RECEIPT_SCHEMA, V.RECEIPT_DIR / "README.md", *sorted(FIXTURES.glob("*.json")),
                     V.COMMON, V.COMMON.parent / "correlation-v1.md"]}
        self.assertEqual(listed, expected)


class OrcaPreviewRegressionTests(unittest.TestCase):
    """Zero-breakage check for the existing orca_preview v1 surface."""

    def test_preview_module(self):
        import tests.test_orca_preview as existing

        suite = unittest.defaultTestLoader.loadTestsFromModule(existing)
        result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
        self.assertEqual(result.failures + result.errors, [])

    def test_preview_output_unchanged(self):
        from examples.orca_preview import preview
        from tests.test_orca_preview import example

        out = preview(**example())
        self.assertFalse(out["execution_allowed"])
        self.assertFalse(out["dispatch"])
        self.assertEqual(out["schema"], "agentos.orca.preview/v1")

    def test_schema_module(self):
        try:
            import tests.check_orca_schema as existing
        except ImportError as exc:  # pragma: no cover - environment dependent
            self.skipTest(f"jsonschema not installed: {exc}")
        suite = unittest.defaultTestLoader.loadTestsFromModule(existing)
        result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
        self.assertEqual(result.failures + result.errors, [])


if __name__ == "__main__":
    unittest.main()
