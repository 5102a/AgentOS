"""Offline contract tests for resource-lease/v1 over correlation E.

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

import lease_validator as V  # noqa: E402

FIXTURES = V.LEASE_DIR / "fixtures"
MANIFEST = V.LEASE_DIR / "manifest.json"
STRUCTURAL = {"schema", "unknown_field", "privacy_leak", "unknown_version", "sdk_permission_claim"}

try:  # optional cross-check with a real Draft 2020-12 implementation
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource
except ImportError:  # pragma: no cover - environment dependent
    Draft202012Validator = None


def load_index():
    return json.loads((FIXTURES / "index.json").read_text(encoding="utf-8"))


def jsonschema_validator():
    common = V.load_json(V.COMMON)
    lease = V.load_json(V.LEASE_SCHEMA)
    registry = Registry().with_resource(common["$id"], Resource.from_contents(common))
    return Draft202012Validator(lease, registry=registry)


class SchemaTests(unittest.TestCase):
    def test_closed_objects(self):
        lease = V.load_json(V.LEASE_SCHEMA)
        common = V.load_json(V.COMMON)
        for schema in (lease, common):
            self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
            self.assertIs(schema["additionalProperties"], False)
        defs = lease["$defs"]
        for name in ("lease", "scope"):
            self.assertIs(defs[name]["additionalProperties"], False, name)
        for name in ("correlation", "provenance"):
            self.assertIs(common["$defs"][name]["additionalProperties"], False, name)

    def test_e_fields_shared(self):
        common = V.load_json(V.COMMON)
        lease = V.load_json(V.LEASE_SCHEMA)
        shared = sorted(common["required"])
        self.assertEqual(shared, sorted(set(shared) & set(lease["required"])))
        self.assertEqual(lease["properties"]["contract"], {"const": "resource-lease/v1"})
        for name in shared:
            if name != "contract":
                self.assertIn("correlation-v1.schema.json", json.dumps(lease["properties"][name]), name)

    def test_permission_isolation_is_a_constant(self):
        lease_def = V.load_json(V.LEASE_SCHEMA)["$defs"]["lease"]
        self.assertEqual(lease_def["properties"]["grants_sdk_permission"], {"const": False})
        self.assertIn("grants_sdk_permission", lease_def["required"])

    def test_managed_resources_only(self):
        scope = V.load_json(V.LEASE_SCHEMA)["$defs"]["scope"]
        self.assertEqual(tuple(scope["properties"]["resource_type"]["enum"]), V.MANAGED_RESOURCE_TYPES)
        self.assertEqual(scope["properties"]["resource_id"], {"$ref": "#/$defs/identifier"})

    def test_generation_and_ttl_bounds(self):
        props = V.load_json(V.LEASE_SCHEMA)["$defs"]["lease"]["properties"]
        for name in ("fencing_token", "generation"):
            self.assertEqual(props[name]["type"], "integer")
            self.assertEqual(props[name]["minimum"], 1)
        self.assertEqual(props["ttl_seconds"]["minimum"], 1)
        self.assertEqual(props["ttl_seconds"]["maximum"], 86400)
        self.assertEqual(tuple(props["state"]["enum"]), V.LEASE_STATES)

    def test_state_gates_are_structural(self):
        gates = V.load_json(V.LEASE_SCHEMA)["allOf"]
        revoked = next(g for g in gates if g["if"]["properties"]["lease"]["properties"]["state"] == {"const": "revoked"})
        self.assertEqual(revoked["then"]["properties"]["status"], {"const": "revoked"})
        released = next(g for g in gates if g["if"]["properties"]["lease"]["properties"]["state"] == {"const": "released"})
        self.assertIn("released_at", released["then"]["properties"]["lease"]["properties"])

    def test_draft202012_meta_schema(self):
        if Draft202012Validator is None:
            self.skipTest("jsonschema not installed")
        for path in (V.COMMON, V.LEASE_SCHEMA):
            Draft202012Validator.check_schema(V.load_json(path))


class FixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.index = load_index()
        cls.validator = V.lease_validator()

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
            "stale_generation", "idempotency_conflict", "double_occupancy", "sdk_permission_claim",
            "ttl_mismatch", "lease_not_active", "digest_mismatch", "schema",
        }
        self.assertLessEqual(required, expects)
        self.assertGreaterEqual(sum(1 for c in cases if c["expect"] == "accept"), 3)
        self.assertGreaterEqual(sum(1 for c in cases if c["expect"] != "accept"), 10)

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

    def test_stale_and_occupancy_contexts(self):
        context = self.index["context"]
        self.assertTrue(context["resource_anchors"])
        self.assertTrue(context["active_leases"])
        self.assertTrue(context["idempotency"])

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
        self.assertEqual(manifest["contract"], "resource-lease/v1")
        for entry in manifest["files"]:
            with self.subTest(path=entry["path"]):
                data = (ROOT / entry["path"]).read_bytes()
                self.assertEqual("sha256:" + hashlib.sha256(data).hexdigest(), entry["sha256"])

    def test_complete(self):
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        listed = {entry["path"] for entry in manifest["files"]}
        expected = {
            str(p.relative_to(ROOT))
            for p in [V.LEASE_SCHEMA, V.LEASE_DIR / "README.md", *sorted(FIXTURES.glob("*.json")),
                      V.COMMON, V.COMMON.parent / "correlation-v1.md"]
        }
        self.assertEqual(listed, expected)


class RegressionTests(unittest.TestCase):
    """Zero-breakage check for the existing orca_preview and decision-receipt surfaces."""

    def _run(self, module_name):
        module = __import__(module_name, fromlist=["*"])
        suite = unittest.defaultTestLoader.loadTestsFromModule(module)
        result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
        self.assertEqual(result.failures + result.errors, [])

    def test_preview_module(self):
        self._run("tests.test_orca_preview")

    def test_decision_receipt_module(self):
        self._run("tests.contracts.decision_receipt.test_decision_receipt")


if __name__ == "__main__":
    unittest.main()
