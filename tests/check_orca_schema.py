"""Draft 2020-12 checks. Run with python3 -B -m unittest tests.check_orca_schema."""

import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator

from examples.orca_preview import preview
from tests.test_orca_preview import (
    AGY_EFFORTS,
    ASTRA,
    HELIUM,
    NEON,
    THIRD_PARTY,
    example,
    fields,
    native_claude,
)


def validator(side):
    path = Path(__file__).parents[1] / "docs" / f"orca-preview.{side}.schema.json"
    schema = json.loads(path.read_text())
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


class SchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.request = validator("input")
        cls.response = validator("output")

    def test_zero_count_only_describes_empty_wait(self):
        req = example()
        _, selection, planning, *_ = fields(req)
        selection.update(count=0, status="wait", shortfall=1, selected=[])
        planning.update(
            ranked=[],
            status="incompatible",
            admission_status="wait",
            shortfall=1,
            admission_shortfall=1,
        )
        self.request.validate(req)
        self.assertIsNone(preview(**req)["candidate"])
        for changes in ({"status": "ok"}, {"shortfall": 0}, {"selected": [{"parts": []}]}):
            previous = selection.copy()
            selection.update(changes)
            self.assertFalse(self.request.is_valid(req))
            selection.update(previous)

    def test_native_claude_catalog(self):
        for model in THIRD_PARTY:
            req = native_claude(model)
            self.request.validate(req)
            result = preview(**req)
            self.response.validate(result)
            self.assertEqual(result["candidate"]["agent"], "claude")
            result["candidate"]["agent"] = "antigravity"
            self.assertFalse(self.response.is_valid(result))
            req["verified_catalog"][0]["native"]["api_helper"] = True
            self.assertFalse(self.request.is_valid(req))
            self.response.validate(preview(**req))

    def test_documented_pairs(self):
        doc = (Path(__file__).parents[1] / "docs" / "orca-preview.md").read_text()
        header = "| client | model | effort | provider_model_id | provider_effort |"
        keys = [s.strip() for s in header.strip("|").split("|")]
        rows = doc.split(header + "\n")[1].split("\n\n")[0].splitlines()[1:]
        catalog = [
            dict(zip(keys, (s.strip() for s in row.strip("|").split("|")), strict=True))
            for row in rows
        ]
        self.assertEqual(len(catalog), 6)
        for model in (NEON, HELIUM):
            for effort in AGY_EFFORTS:
                req = example("agy", model, effort)
                req["verified_catalog"] = catalog
                self.request.validate(req)
                result = preview(**req)
                self.response.validate(result)
                self.assertEqual(
                    result["candidate"],
                    {
                        "agent": "antigravity",
                        "model": model,
                        "effort": effort,
                    },
                )

    def test_reject_wrong_bindings(self):
        for changes in (
            {"client": "codex"},
            {"provider_model_id": HELIUM},
            {"provider_model_id": "gemini-4-neon-high"},
            {"provider_effort": "medium"},
            *({"provider_model_id": model} for model in THIRD_PARTY),
            *(
                {"effort": effort, "provider_effort": effort}
                for effort in ("low", "max", "persistent")
            ),
        ):
            req = example("agy", NEON)
            req["verified_catalog"][0].update(changes)
            self.assertFalse(self.request.is_valid(req))
            result = preview(**req)
            self.assertIsNone(result["candidate"])
            self.response.validate(result)

    def test_scope_overreach_rejected_on_both_layers(self):
        for extra in ({"useG1Credits": True}, {"funding": "wallet"}, {"proof": "manual"}):
            req = example()
            req["expected_scope"].update(extra)
            self.assertFalse(self.request.is_valid(req))
            result = preview(**req)
            self.assertIn("scope_overreach", result["hard_blockers"])
            self.assertIsNone(result["candidate"])
            self.response.validate(result)
        req = example()
        req["expected_scope"]["author"] = "codex"
        self.assertFalse(self.request.is_valid(req))
        result = preview(**req)
        self.assertIn("author_or_vendor", result["hard_blockers"])
        self.assertIsNone(result["candidate"])
        self.response.validate(result)

    def test_review_identity(self):
        req = example()
        route, _, planning, *_ = fields(req)
        route["kind"] = planning["kind"] = "review"
        planning["excluded_vendors"] = ["google"]
        req["expected_scope"]["author"] = "agy"
        self.assertFalse(self.request.is_valid(req))
        for model in (ASTRA, *THIRD_PARTY, HELIUM, NEON):
            req["expected_scope"]["author_model"] = model
            self.assertEqual(self.request.is_valid(req), model in (HELIUM, NEON))
            self.response.validate(preview(**req))

    def test_reject_forged_output(self):
        for changes in (
            {"agent": "codex"},
            {"model": HELIUM},
            {"model": THIRD_PARTY[0]},
            {"effort": "low"},
            {"effort": "max"},
        ):
            out = preview(**example("agy", NEON))
            out["candidate"].update(changes)
            self.assertFalse(self.response.is_valid(out))
        for name in ("seats", "ranked"):
            out = preview(**example("agy", NEON))
            out[name][0]["vendor"] = "anthropic"
            self.assertFalse(self.response.is_valid(out))
        out = preview(**example("agy", THIRD_PARTY[0]))
        self.response.validate(out)
        out["ranked"][0]["vendor"] = "google"
        self.assertFalse(self.response.is_valid(out))
