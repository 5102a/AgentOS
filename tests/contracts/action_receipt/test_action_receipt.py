"""Offline contract tests for action-receipt/v1 over correlation E.

Run from the repository root: `python3 -B -m unittest discover -s tests`.
Standard library only; jsonschema cross-checks are skipped when unavailable.
"""

import hashlib
import io
import json
from copy import deepcopy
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


class AdversarialTests(unittest.TestCase):
    """Fail-closed checks for timestamp, path-prefix, chain and policy bypasses."""

    @classmethod
    def setUpClass(cls):
        cls.index = load_index()
        cls.validator = V.action_validator()
        cls.base = V.load_json(FIXTURES / "positive-broker-fixed-put.json")

    def receipt(self, **over):
        receipt = deepcopy(self.base)
        receipt["correlation"].update(over.pop("correlation", {}))
        receipt["provenance"].update(over.pop("provenance", {}))
        receipt["action"].update(over.pop("action", {}))
        receipt.update(over)
        receipt["digest"] = V.canonical_digest(receipt)
        return receipt

    def context(self, **over):
        context = deepcopy(self.index["context"])
        context.update(over)
        return context

    def test_illegal_calendar_timestamps(self):
        illegal = "2027-13-45T99:99:99Z"
        for top in ({"issued_at": illegal}, {"expires_at": illegal}, {"status": "revoked", "revoked_at": illegal}):
            with self.subTest(top=top):
                self.assertEqual(V.verify(self.receipt(**top), self.context(), self.validator), "schema")
        for action in ({"resolved_at": illegal}, {"resolved_at": "2027-02-30T11:05:00Z"}):
            with self.subTest(action=action):
                self.assertEqual(V.verify(self.receipt(action=action), self.context(), self.validator), "schema")
        for now in (illegal, "2027-01-15T12:00:00", None, 12, ""):
            with self.subTest(now=now):
                self.assertEqual(V.verify(self.base, self.context(now=now), self.validator), "schema")
        context = self.context()
        del context["now"]
        self.assertEqual(V.verify(self.base, context, self.validator), "schema")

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
                self.assertEqual(V.verify(self.receipt(action={"resolved_at": value}), self.context(), self.validator), "schema")
                self.assertEqual(V.verify(self.base, self.context(now=value), self.validator), "schema")

    def test_illegal_last_sequence(self):
        for value in (False, True, 1.0, "0", -1, [], {}):
            with self.subTest(value=value):
                self.assertEqual(V.verify(self.base, self.context(last_sequence=value), self.validator), "schema")
        self.assertEqual(V.verify(self.base, self.context(last_sequence=None), self.validator), "accept")
        self.assertEqual(V.verify(self.base, self.context(last_sequence=0), self.validator), "accept")

    def test_sequence_gap_fork_and_self_loop(self):
        parent = "rcpt-action-parent-0001"
        digest = "sha256:" + "2" * 64
        parents = {parent: digest, "rcpt-action-parent-0002": "sha256:" + "4" * 64}
        chained = {"sequence": 3, "parent_receipt_id": parent, "parent_digest": digest}
        self.assertEqual(V.verify(self.receipt(correlation=chained), self.context(last_sequence=1, parents=parents), self.validator), "out_of_order")
        self.assertEqual(
            V.verify(self.receipt(correlation=chained), self.context(last_sequence=2, last_receipt_id="rcpt-action-parent-0002", parents=parents), self.validator),
            "broken_chain",
        )
        loop_id = "rcpt-action-self-loop-0001"
        loop_digest = "sha256:" + "5" * 64
        loop = self.receipt(receipt_id=loop_id, correlation={"sequence": 2, "parent_receipt_id": loop_id, "parent_digest": loop_digest})
        self.assertEqual(V.verify(loop, self.context(last_sequence=1, parents={loop_id: loop_digest}), self.validator), "broken_chain")
        aligned = self.receipt(correlation={"sequence": 2, "parent_receipt_id": parent, "parent_digest": digest})
        self.assertEqual(
            V.verify(aligned, self.context(last_sequence=1, last_receipt_id=parent, parents=parents), self.validator),
            "accept",
        )

    def test_path_and_credential_bypasses(self):
        texts = (
            "file:///Users/synthetic-operator/x",
            "path:/Users/synthetic-operator/x",
            "(/Users/synthetic-operator/x)",
            "[/home/synthetic-operator/x]",
            "{/private/var/synthetic}",
            ",/opt/synthetic",
            "C:/Users/synthetic-operator/x",
            "C:\\Users\\synthetic-operator\\x",
            "xoxb-1234567890-abcdefghij",
            "AKIA1234567890ABCDEF",
            "passwd=hunter2",
        )
        for text in texts:
            with self.subTest(text=text):
                receipt = self.receipt(action={"reason": text})
                self.assertEqual(V.verify(receipt, self.context(), self.validator), "privacy_leak")
                self.assertTrue(V.privacy_violations(receipt))
                if Draft202012Validator is not None:
                    self.assertFalse(jsonschema_validator().is_valid(receipt))

    def test_policy_tier_requires_ref(self):
        policy = {
            "tier": "policy",
            "broker_id": None,
            "broker_digest": None,
            "policy_ref": None,
        }
        action = {"evidence_tier": "policy", "outcome": "failed", "strong_audit": False, "enforcement_confirmed": False}
        receipt = self.receipt(provenance=policy, action=action)
        self.assertEqual(V.verify(receipt, self.context(), self.validator), "schema")
        if Draft202012Validator is not None:
            self.assertFalse(jsonschema_validator().is_valid(receipt))
        receipt = self.receipt(provenance=dict(policy, policy_ref="policy-synthetic-0001"), action=action)
        self.assertEqual(V.verify(receipt, self.context(), self.validator), "accept")
        if Draft202012Validator is not None:
            self.assertTrue(jsonschema_validator().is_valid(receipt))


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
