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
from copy import deepcopy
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
        self.assertEqual(lease_def["properties"]["grants_sdk_permission"], {"type": "boolean", "const": False})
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
            r"(?<![A-Za-z0-9_-])xoxb-[A-Za-z0-9-]{8,}",
            r"(?<![A-Za-z0-9_-])AKIA[0-9A-Z]{16}",
            r"(?<![A-Za-z0-9_-])passwd=",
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
                self.assertEqual(js.is_valid(receipt), case.get("schema_valid", case["expect"] not in STRUCTURAL))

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
        cls.validator = V.lease_validator()
        cls.base = V.load_json(FIXTURES / "positive-active.json")

    def receipt(self, **over):
        receipt = deepcopy(self.base)
        receipt["correlation"].update(over.pop("correlation", {}))
        receipt["lease"].update(over.pop("lease", {}))
        receipt["provenance"].update(over.pop("provenance", {}))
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
                receipt = self.receipt(**top)
                self.assertEqual(V.verify(receipt, self.context(accept_revocation=True), self.validator), "schema")
        for key in ("acquired_at", "released_at"):
            with self.subTest(lease=key):
                lease = {key: illegal}
                if key == "released_at":
                    lease["state"] = "released"
                self.assertEqual(V.verify(self.receipt(lease=lease), self.context(), self.validator), "schema")
        self.assertEqual(V.verify(self.receipt(lease={"acquired_at": "2027-02-30T11:00:00Z"}), self.context(), self.validator), "schema")
        for now in (illegal, "2027-01-15T12:00:00", None, 12, ""):
            with self.subTest(now=now):
                context = self.context(now=now)
                self.assertEqual(V.verify(self.base, context, self.validator), "schema")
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
                self.assertEqual(V.verify(self.receipt(status="revoked", revoked_at=value), self.context(accept_revocation=True), self.validator), "schema")
                self.assertEqual(V.verify(self.receipt(lease={"acquired_at": value}), self.context(), self.validator), "schema")
                self.assertEqual(V.verify(self.receipt(lease={"state": "released", "released_at": value}), self.context(), self.validator), "schema")
                self.assertEqual(V.verify(self.base, self.context(now=value), self.validator), "schema")

    def test_illegal_last_sequence(self):
        for value in (False, True, 1.0, "0", -1, [], {}):
            with self.subTest(value=value):
                self.assertEqual(V.verify(self.base, self.context(last_sequence=value), self.validator), "schema")
        self.assertEqual(V.verify(self.base, self.context(last_sequence=None), self.validator), "accept")
        self.assertEqual(V.verify(self.base, self.context(last_sequence=0), self.validator), "accept")
        self.assertEqual(V.verify(self.receipt(correlation={"sequence": 2, "parent_receipt_id": "rcpt-lease-parent-0001", "parent_digest": "sha256:" + "2" * 64}), self.context(last_sequence=1), self.validator), "accept")

    def test_path_and_credential_bypasses(self):
        texts = (
            "file:///Users/example/workspace/lease.log",
            "path:/Users/example/workspace/lease.log",
            "(/Users/example/workspace/lease.log)",
            "[/home/example/lease]",
            "C:/Users/example/lease.log",
            "C:\\Users\\example\\lease.log",
            "xoxb-1234567890-abcdefghij",
            "AKIA1234567890ABCDEF",
            "passwd=hunter2",
        )
        for text in texts:
            with self.subTest(text=text):
                receipt = self.receipt(lease={"reason": text})
                self.assertEqual(V.verify(receipt, self.context(), self.validator), "privacy_leak")
                self.assertTrue(V.privacy_violations(receipt))
                if Draft202012Validator is not None:
                    self.assertFalse(jsonschema_validator().is_valid(receipt))

    def test_grants_sdk_permission_is_boolean_false_only(self):
        # 0 == 0.0 == False in Python; only the boolean false is accepted.
        for value in (0, 0.0, None, "false", [], {}, 1):
            with self.subTest(value=value):
                receipt = self.receipt(lease={"grants_sdk_permission": value})
                self.assertEqual(V.verify(receipt, self.context(), self.validator), "schema")
                self.assertTrue(self.validator.errors(receipt))
                if Draft202012Validator is not None:
                    self.assertFalse(jsonschema_validator().is_valid(receipt))
        receipt = self.receipt()
        del receipt["lease"]["grants_sdk_permission"]
        receipt["digest"] = V.canonical_digest(receipt)
        self.assertEqual(V.verify(receipt, self.context(), self.validator), "schema")
        self.assertEqual(V.verify(self.receipt(lease={"grants_sdk_permission": True}), self.context(), self.validator), "sdk_permission_claim")
        self.assertEqual(V.verify(self.receipt(), self.context(), self.validator), "accept")

    def test_context_shape_fails_closed(self):
        other = self.context()["active_leases"][0]
        for key in ("acquired_at", "expires_at"):
            for value in ("2027-13-45T99:99:99Z", "2027-01-15 11:30:00Z", None, 12, "2027-01-15T11:30:00"):
                with self.subTest(key=key, value=value):
                    context = self.context(active_leases=[dict(other, **{key: value})])
                    self.assertEqual(V.verify(self.base, context, self.validator), "schema")
        for context in (self.context(active_leases=["x"]), self.context(active_leases=[{"resource_id": "slot-build-02"}])):
            self.assertEqual(V.verify(self.base, context, self.validator), "schema")
        anchored = self.receipt(lease={"scope": dict(self.base["lease"]["scope"], resource_id="slot-build-01")})
        anchors = self.context()["resource_anchors"]["slot-build-01"]
        for key in ("fencing_token", "generation"):
            for value in (True, False, 4.0, "4", None):
                with self.subTest(anchor=key, value=value):
                    context = self.context(resource_anchors={"slot-build-01": dict(anchors, **{key: value})})
                    self.assertEqual(V.verify(anchored, context, self.validator), "schema")
        for value in (True, 7.0, "7"):
            with self.subTest(lease_anchor=value):
                self.assertEqual(V.verify(self.base, self.context(lease_anchors={"lease-synthetic-0001": value}), self.validator), "schema")
        # The same anchors with plain integers neither reject a newer lease nor let an older one through.
        self.assertEqual(V.verify(anchored, self.context(), self.validator), "accept")
        self.assertEqual(V.verify(self.receipt(lease={"scope": anchored["lease"]["scope"], "fencing_token": 4}), self.context(), self.validator), "stale_generation")
        self.assertEqual(V.verify(self.base, self.context(lease_anchors={"lease-synthetic-0001": 5}), self.validator), "stale_generation")

    def test_policy_tier_requires_ref(self):
        receipt = self.receipt(provenance={"tier": "policy", "broker_id": None, "broker_digest": None})
        self.assertEqual(V.verify(receipt, self.context(), self.validator), "schema")
        if Draft202012Validator is not None:
            self.assertFalse(jsonschema_validator().is_valid(receipt))
        receipt = self.receipt(provenance={"tier": "policy", "policy_ref": "policy-synthetic-0001", "broker_id": None, "broker_digest": None})
        self.assertEqual(V.verify(receipt, self.context(), self.validator), "accept")

    def test_sequence_gap_fork_and_self_loop(self):
        parent = "rcpt-lease-parent-0001"
        digest = "sha256:" + "2" * 64
        parents = {parent: digest, "rcpt-lease-parent-0002": "sha256:" + "4" * 64}
        chained = {"sequence": 3, "parent_receipt_id": parent, "parent_digest": digest}
        gap = self.receipt(correlation=chained)
        self.assertEqual(V.verify(gap, self.context(last_sequence=1, parents=parents), self.validator), "out_of_order")
        self.assertEqual(V.verify(self.receipt(correlation={"sequence": 1}), self.context(last_sequence=2), self.validator), "out_of_order")
        fork = self.receipt(correlation=chained)
        self.assertEqual(
            V.verify(fork, self.context(last_sequence=2, last_receipt_id="rcpt-lease-parent-0002", parents=parents), self.validator),
            "broken_chain",
        )
        loop_id = "rcpt-lease-self-loop-0001"
        loop_digest = "sha256:" + "5" * 64
        loop = self.receipt(receipt_id=loop_id, correlation={"sequence": 2, "parent_receipt_id": loop_id, "parent_digest": loop_digest})
        self.assertEqual(
            V.verify(loop, self.context(last_sequence=1, parents={loop_id: loop_digest}), self.validator),
            "broken_chain",
        )
        aligned = self.receipt(correlation={"sequence": 2, "parent_receipt_id": parent, "parent_digest": digest})
        self.assertEqual(
            V.verify(aligned, self.context(last_sequence=1, last_receipt_id=parent, parents=parents), self.validator),
            "accept",
        )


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
