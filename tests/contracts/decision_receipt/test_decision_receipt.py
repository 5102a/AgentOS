"""Offline contract tests for decision-receipt/v1 and correlation E.

Run from the repository root: `python3 -B -m unittest discover -s tests`.
Standard library only; jsonschema cross-checks are skipped when unavailable.
"""

import hashlib
import io
import json
import sys
import unittest
from copy import deepcopy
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
                expected = case.get("schema_valid", case["expect"] not in structural)
                self.assertEqual(js.is_valid(receipt), expected)

    def test_stdlib_matches_jsonschema(self):
        if Draft202012Validator is None:
            self.skipTest("jsonschema not installed")
        js = jsonschema_validator()
        for case in self.index["cases"]:
            with self.subTest(case=case["file"]):
                receipt = V.load_json(FIXTURES / case["file"])
                self.assertEqual(not self.validator.errors(receipt), js.is_valid(receipt))


class AdversarialTests(unittest.TestCase):
    """Fail-closed checks for timestamp, path-prefix and chain bypasses."""

    @classmethod
    def setUpClass(cls):
        cls.index = load_index()
        cls.validator = V.receipt_validator()
        cls.base = V.load_json(FIXTURES / "positive-admitted.json")

    def receipt(self, **over):
        receipt = deepcopy(self.base)
        receipt["correlation"].update(over.pop("correlation", {}))
        receipt.update(over)
        receipt["digest"] = V.canonical_digest(receipt)
        return receipt

    def context(self, **over):
        context = dict(self.index["context"])
        context.update(over)
        return context

    def test_illegal_calendar_timestamps(self):
        for issued, expires in (
            ("2027-13-45T99:99:99Z", "2027-13-46T99:99:99Z"),
            ("2027-02-30T11:00:00Z", "2027-02-30T13:00:00Z"),
            ("2027-01-15T11:00:00", "2027-01-15T13:00:00Z"),
        ):
            with self.subTest(issued=issued):
                receipt = self.receipt(issued_at=issued, expires_at=expires)
                self.assertEqual(V.verify(receipt, self.context(), self.validator), "schema")
        revoked = self.receipt(status="revoked", revoked_at="2027-13-45T99:99:99Z")
        self.assertEqual(V.verify(revoked, self.context(), self.validator), "schema")
        for now in ("2027-13-45T99:99:99Z", "2027-01-15T12:00:00", None, 12):
            with self.subTest(now=now):
                self.assertEqual(V.verify(self.base, self.context(now=now), self.validator), "schema")

    def test_path_and_credential_bypasses(self):
        texts = (
            "file:///Users/synthetic-operator/x",
            "path:/Users/synthetic-operator/x",
            "(/Users/synthetic-operator/x)",
            "[/home/synthetic-operator/x]",
            "{/private/var/synthetic}",
            "</tmp/synthetic>",
            ",/opt/synthetic",
            "C:/Users/synthetic-operator/x",
            "xoxb-1234567890-abcdefghij",
            "AKIA1234567890ABCDEF",
            "passwd=hunter2",
        )
        for text in texts:
            with self.subTest(text=text):
                receipt = self.receipt()
                receipt["decision"]["execution_blockers"] = [text]
                receipt["digest"] = V.canonical_digest(receipt)
                self.assertEqual(V.verify(receipt, self.context(), self.validator), "privacy_leak")
                self.assertTrue(V.privacy_violations(receipt))
                if Draft202012Validator is not None:
                    self.assertFalse(jsonschema_validator().is_valid(receipt))

    def test_sequence_gap_fork_and_self_loop(self):
        parents = {"rcpt-parent-00000001": "sha256:" + "2" * 64, "rcpt-parent-00000002": "sha256:" + "4" * 64}
        gap = self.receipt(correlation={"sequence": 3, "parent_receipt_id": "rcpt-parent-00000001", "parent_digest": parents["rcpt-parent-00000001"]})
        self.assertEqual(V.verify(gap, self.context(last_sequence=1, parents=parents), self.validator), "out_of_order")
        fork = self.receipt(correlation={"sequence": 3, "parent_receipt_id": "rcpt-parent-00000001", "parent_digest": parents["rcpt-parent-00000001"]})
        self.assertEqual(
            V.verify(fork, self.context(last_sequence=2, last_receipt_id="rcpt-parent-00000002", parents=parents), self.validator),
            "broken_chain",
        )
        loop_id = "rcpt-self-loop-0001"
        loop_digest = "sha256:" + "5" * 64
        loop = self.receipt(receipt_id=loop_id, correlation={"sequence": 2, "parent_receipt_id": loop_id, "parent_digest": loop_digest})
        self.assertEqual(
            V.verify(loop, self.context(last_sequence=1, parents={loop_id: loop_digest}), self.validator),
            "broken_chain",
        )
        self.assertEqual(
            V.verify(self.receipt(correlation={"sequence": 2, "parent_receipt_id": "rcpt-parent-00000001", "parent_digest": parents["rcpt-parent-00000001"]}),
                     self.context(last_sequence=1, last_receipt_id="rcpt-parent-00000001", parents=parents), self.validator),
            "accept",
        )

    def test_strict_timestamp_format_and_overflow(self):
        bad = (
            "2027-01-15 12:00:00+00:00",
            "2027-01-15t12:00:00Z",
            "0001-01-01T00:00:00+00:01",
            "9999-12-31T23:59:59-00:01",
            "0001-01-01T00:00:00+23:59",
            "9999-12-31T23:59:59-23:59",
        )
        for value in bad:
            with self.subTest(value=value):
                self.assertIsNone(V._parse_time(value))
                self.assertEqual(V.verify(self.receipt(issued_at=value), self.context(), self.validator), "schema")
                self.assertEqual(V.verify(self.receipt(expires_at=value), self.context(), self.validator), "schema")
                revoked = self.receipt(status="revoked", revoked_at=value)
                self.assertEqual(V.verify(revoked, self.context(), self.validator), "schema")
                self.assertEqual(V.verify(self.base, self.context(now=value), self.validator), "schema")

    def test_illegal_last_sequence(self):
        for value in (False, True, 1.0, "0", -1):
            with self.subTest(value=value):
                self.assertEqual(
                    V.verify(self.base, self.context(last_sequence=value), self.validator), "schema"
                )
        self.assertEqual(V.verify(self.base, self.context(last_sequence=None), self.validator), "accept")
        self.assertEqual(V.verify(self.base, self.context(last_sequence=0), self.validator), "accept")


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
