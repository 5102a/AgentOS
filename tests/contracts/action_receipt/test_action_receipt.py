"""Offline contract tests for action-receipt/v1 over correlation E.

Run from the repository root: `python3 -B -m unittest discover -s tests`.
Standard library only; jsonschema cross-checks are skipped when unavailable.
"""

import hashlib
import io
import json
import re
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
for path in (str(ROOT), str(HERE)):
    if path not in sys.path:
        sys.path.insert(0, path)

import action_validator as V  # noqa: E402

FIXTURES = V.ACTION_DIR / "fixtures"
MANIFEST = V.ACTION_DIR / "manifest.json"
STRUCTURAL = {
    "schema", "unknown_field", "privacy_leak", "unknown_version",
    "weak_evidence_escalation", "deny_requested_spoof",
}

try:  # optional cross-check with a real Draft 2020-12 implementation
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource
except ImportError:  # pragma: no cover - environment dependent
    Draft202012Validator = None


def load_index():
    return json.loads((FIXTURES / "index.json").read_text(encoding="utf-8"))


def jsonschema_validator():
    common = V.load_json(V.COMMON)
    action = V.load_json(V.ACTION_SCHEMA)
    registry = Registry().with_resource(common["$id"], Resource.from_contents(common))
    return Draft202012Validator(action, registry=registry)


class SchemaTests(unittest.TestCase):
    def test_closed_objects(self):
        action = V.load_json(V.ACTION_SCHEMA)
        common = V.load_json(V.COMMON)
        for schema in (action, common):
            self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
            self.assertIs(schema["additionalProperties"], False)
        self.assertIs(action["$defs"]["action"]["additionalProperties"], False)
        for name in ("correlation", "provenance"):
            self.assertIs(common["$defs"][name]["additionalProperties"], False, name)

    def test_e_fields_shared(self):
        common = V.load_json(V.COMMON)
        action = V.load_json(V.ACTION_SCHEMA)
        shared = sorted(common["required"])
        self.assertEqual(shared, sorted(set(shared) & set(action["required"])))
        self.assertEqual(action["properties"]["contract"], {"const": "action-receipt/v1"})
        for name in shared:
            if name != "contract":
                self.assertIn("correlation-v1.schema.json", json.dumps(action["properties"][name]), name)

    def test_action_surface(self):
        props = V.load_json(V.ACTION_SCHEMA)["$defs"]["action"]["properties"]
        self.assertEqual(tuple(props["action_kind"]["enum"]), V.ACTION_KINDS)
        self.assertEqual(tuple(props["outcome"]["enum"]), V.OUTCOMES)
        self.assertEqual(tuple(V.load_json(V.ACTION_SCHEMA)["$defs"]["tier"]["enum"]), V.TIERS)
        for name in ("strong_audit", "enforcement_confirmed"):
            self.assertEqual(props[name], {"type": "boolean"}, name)
        self.assertIn("decision_receipt_id", V.load_json(V.ACTION_SCHEMA)["$defs"]["action"]["required"])

    def test_weak_evidence_cannot_claim_strong_audit(self):
        gates = json.dumps(V.load_json(V.ACTION_SCHEMA)["allOf"])
        self.assertIn('"strong_audit"', gates)
        self.assertIn('"deny_requested"', gates)
        self.assertIn('"enforcement_confirmed"', gates)

    def test_draft202012_meta_schema(self):
        if Draft202012Validator is None:
            self.skipTest("jsonschema not installed")
        for path in (V.COMMON, V.ACTION_SCHEMA):
            Draft202012Validator.check_schema(V.load_json(path))


class FixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.index = load_index()
        cls.validator = V.action_validator()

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
        cases = self.index["cases"]
        expects = {case["expect"] for case in cases}
        required = {
            "accept", "cross_task", "out_of_order", "replay", "expired", "revoked",
            "unknown_version", "broken_chain", "broker_spoof", "unknown_field", "privacy_leak",
            "weak_evidence_escalation", "deny_requested_spoof", "stale_fencing_token",
            "digest_mismatch", "schema",
        }
        self.assertLessEqual(required, expects)
        self.assertGreaterEqual(sum(1 for c in cases if c["expect"] == "accept"), 3)
        self.assertGreaterEqual(sum(1 for c in cases if c["expect"] != "accept"), 10)

    def test_receipt_ids_unique(self):
        ids = [V.load_json(FIXTURES / c["file"])["receipt_id"] for c in self.index["cases"]]
        self.assertEqual(len(ids), len(set(ids)))
        replay = next(c for c in self.index["cases"] if c["expect"] == "replay")
        self.assertIn(V.load_json(FIXTURES / replay["file"])["receipt_id"], self.index["context"]["seen_receipt_ids"])

    def test_no_leaks_in_fixtures(self):
        for case in self.index["cases"]:
            receipt = V.load_json(FIXTURES / case["file"])
            if case["expect"] != "privacy_leak":
                with self.subTest(case=case["file"]):
                    self.assertEqual(V.privacy_violations(receipt), [])

    def test_no_absolute_paths_or_credentials(self):
        patterns = (
            r"/(Users|home|private|var|tmp|opt|etc|Volumes)/",
            r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9]{8,}",
            r"(?<![A-Za-z0-9_-])ghp_[A-Za-z0-9]{8,}",
            r"BEGIN [A-Z ]*PRIVATE KEY",
        )
        for case in self.index["cases"]:
            if case["expect"] == "privacy_leak":
                continue
            text = (FIXTURES / case["file"]).read_text(encoding="utf-8")
            with self.subTest(case=case["file"]):
                for pattern in patterns:
                    self.assertIsNone(re.search(pattern, text), pattern)

    def test_positive_fixtures_are_honest(self):
        for case in self.index["cases"]:
            if case["expect"] != "accept":
                continue
            receipt = V.load_json(FIXTURES / case["file"])
            action = receipt["action"]
            with self.subTest(case=case["file"]):
                self.assertEqual(action["evidence_tier"], receipt["provenance"]["tier"])
                if action["strong_audit"] or action["enforcement_confirmed"]:
                    self.assertEqual(receipt["provenance"]["tier"], "broker")
                if action["outcome"] == "deny_requested":
                    self.assertFalse(action["strong_audit"] or action["enforcement_confirmed"])

    def test_jsonschema_agrees(self):
        if Draft202012Validator is None:
            self.skipTest("jsonschema not installed")
        js = jsonschema_validator()
        for case in self.index["cases"]:
            with self.subTest(case=case["file"]):
                receipt = V.load_json(FIXTURES / case["file"])
                self.assertEqual(js.is_valid(receipt), case["expect"] not in STRUCTURAL)


class ManifestTests(unittest.TestCase):
    def test_digests(self):
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        self.assertEqual(manifest["algorithm"], "sha256")
        self.assertEqual(manifest["contract"], "action-receipt/v1")
        for entry in manifest["files"]:
            with self.subTest(path=entry["path"]):
                data = (ROOT / entry["path"]).read_bytes()
                self.assertEqual("sha256:" + hashlib.sha256(data).hexdigest(), entry["sha256"])

    def test_complete(self):
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        listed = {entry["path"] for entry in manifest["files"]}
        expected = {
            str(p.relative_to(ROOT))
            for p in [V.ACTION_SCHEMA, V.ACTION_DIR / "README.md", *sorted(FIXTURES.glob("*.json")),
                      V.COMMON, V.COMMON.parent / "correlation-v1.md"]
        }
        self.assertEqual(listed, expected)


class RegressionTests(unittest.TestCase):
    """Zero-breakage check for the existing orca_preview, decision-receipt and lease surfaces."""

    def _run(self, module_name):
        module = __import__(module_name, fromlist=["*"])
        suite = unittest.defaultTestLoader.loadTestsFromModule(module)
        result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
        self.assertEqual(result.failures + result.errors, [])

    def test_preview_module(self):
        self._run("tests.test_orca_preview")

    def test_decision_receipt_module(self):
        self._run("tests.contracts.decision_receipt.test_decision_receipt")

    def test_resource_lease_module(self):
        self._run("tests.contracts.resource_lease.test_resource_lease")


if __name__ == "__main__":
    unittest.main()
