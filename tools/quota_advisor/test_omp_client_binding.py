"""Offline verification of the real OMP client binding and legacy migration."""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import omp_client
from receipts import UNLIMITED

DS, GLM, MM = UNLIMITED
PREFIX = omp_client.PREFIX
F = omp_client.F_VARIANT


def config_text(default=PREFIX + DS):
    return (
        "setupVersion: 3\n"
        "defaultThinkingLevel: high\n"
        "modelRoles:\n"
        f"  default: {default}\n"
        "retry:\n"
        "  enabled: false\n"
    )


def models_text(ids=(DS, GLM, MM), efforts=None):
    efforts = ["low", "medium", "high", "xhigh", "max"] if efforts is None else efforts
    rows = [
        {"id": "anthropic-compat/" + m, "thinking": {"mode": "budget", "efforts": efforts}}
        for m in ids
    ]
    return json.dumps({"providers": {"astergate-local": {"models": rows}}})


def view(ids=(DS, GLM, MM), efforts=None, default=PREFIX + DS):
    return omp_client.load(config_text(default), models_text(ids, efforts))


def entry(model, efforts, bindings=None):
    return {
        "client": "omp",
        "bindings": bindings if bindings is not None else [PREFIX + model],
        "pools": ["omp"],
        "efforts": list(efforts),
    }


def clean_billing():
    return {
        "funding": "coding_plan",
        "covered": True,
        "active_wallet_use": False,
        "paid_fallback": False,
        "recharge_usd": 0.0,
        "balanceUsd": 0.0,
    }


class Binding(unittest.TestCase):
    def test_exact_three_models_and_real_efforts(self):
        v = view()
        self.assertEqual(v["default"], PREFIX + DS)
        self.assertEqual(v["default_level"], "high")
        for model in (DS, GLM, MM):
            self.assertEqual(v["bindings"][model], PREFIX + model)
            self.assertEqual(
                omp_client.verify_binding(PREFIX + model, v), (model, None)
            )
            # Native non-OpenAI vendors stay distinct on one shared client.
            self.assertEqual(
                omp_client.validate_entry(
                    model, entry(model, ["medium", "high", "xhigh"]), v
                ),
                None,
            )
            self.assertIsNone(omp_client.verify_effort(model, "xhigh", v))
        # Only efforts the client actually declares count.
        self.assertEqual(
            omp_client.validate_entry(DS, entry(DS, ["max"]), v), None
        )
        self.assertIsNotNone(
            omp_client.validate_entry(DS, entry(DS, ["low"]), v)
        )
        self.assertIsNotNone(omp_client.verify_effort(DS, "max", view(efforts=["high"])))

    def test_f_variant_and_wrong_prefix_rejected(self):
        v = view()
        for bad in (PREFIX + F, F, "astergate-local/" + DS, PREFIX + "kimi-k3.2-flash"):
            with self.subTest(bad=bad):
                self.assertIsNone(omp_client.verify_binding(bad, v)[0])
        self.assertIn("无后缀", omp_client.verify_binding(PREFIX + F, v)[1])
        self.assertFalse(omp_client.binding_matches(PREFIX + F, PREFIX + DS))
        self.assertIsNone(omp_client.binding(F))
        self.assertEqual(omp_client.binding(DS), PREFIX + DS)

    def test_vela_and_pool_substitution_rejected(self):
        v = view()
        spec = entry(DS, ["high"])
        for change in (
            {"client": "vela"},
            {"pools": ["vela"]},
            {"slot": "vela"},
            {"bindings": [PREFIX + DS, PREFIX + GLM]},
            {"bindings": []},
            {"efforts": []},
            {"efforts": ["low"]},
        ):
            with self.subTest(change=change):
                self.assertIsNotNone(
                    omp_client.validate_entry(DS, {**spec, **change}, v)
                )
        self.assertIsNotNone(
            omp_client.validate_entry(GLM, entry(GLM, ["high"], [PREFIX + DS]), v)
        )

    def test_missing_declaration_fails_closed(self):
        v = view(ids=(DS, GLM))
        self.assertNotIn(MM, v["bindings"])
        self.assertIsNotNone(
            omp_client.validate_entry(MM, entry(MM, ["high"]), v)
        )
        empty = view(efforts=[])
        self.assertEqual(empty["bindings"], {})
        self.assertEqual(empty["efforts"], {})
        bad = omp_client.load(config_text(), "not json")
        self.assertEqual(bad["bindings"], {})
        # Default pointing at F never verifies F or grants it as D.
        f_view = omp_client.load(config_text(PREFIX + F), models_text())
        self.assertEqual(f_view["default"], PREFIX + F)
        self.assertIsNone(omp_client.verify_binding(PREFIX + F, f_view)[0])
        self.assertEqual(f_view["bindings"].get(DS), PREFIX + DS)


class Migration(unittest.TestCase):
    def routing(self):
        return {
            "review_at": 100,
            "models": {
                "gpt-6.3-astra": {"client": "codex", "pools": ["codex"]},
            },
        }

    def test_installed_legacy_single_binding_migrates(self):
        settings = {
            "models": {"codex": "gpt-6.3-astra", "omp": PREFIX + DS},
            "od_verified": False,
        }
        out = omp_client.migrate(
            settings, self.routing(), config_text(), models_text(), clean_billing()
        )
        self.assertEqual(out["gaps"], [])
        self.assertIs(out["od_verified"], False)
        self.assertTrue(out["risk_checks_preserved"])
        self.assertEqual(out["settings"]["models"]["omp"], PREFIX + DS)
        self.assertEqual(out["settings"]["models"]["codex"], "gpt-6.3-astra")
        models = out["routing"]["models"]
        for model in (DS, GLM, MM):
            self.assertEqual(models[model]["bindings"], [PREFIX + model])
            self.assertEqual(models[model]["client"], "omp")
            self.assertEqual(
                models[model]["efforts"], ["medium", "high", "xhigh", "max"]
            )
        self.assertEqual(models["gpt-6.3-astra"]["client"], "codex")
        # A legacy F binding is reported as a gap and never rewritten to 1214.
        f_settings = {"models": {"codex": "gpt-6.3-astra", "omp": PREFIX + F}}
        f_out = omp_client.migrate(
            f_settings, self.routing(), config_text(), models_text(),
            clean_billing(),
        )
        self.assertNotIn("omp", f_out["settings"]["models"])
        self.assertTrue(any("无后缀" in g for g in f_out["gaps"]))
        self.assertTrue(any("无后缀" in g for g in f_out["gaps"]))
        # An F default in the client config is never rewritten either.
        f_default = omp_client.migrate(
            settings, self.routing(), config_text(PREFIX + F), models_text(),
            clean_billing(),
        )
        self.assertNotIn("omp", f_default["settings"]["models"])

    def test_missing_client_declarations_rejected(self):
        out = omp_client.migrate(
            {"models": {"omp": PREFIX + F}}, self.routing(),
            config_text(), models_text(ids=(GLM,)), clean_billing(),
        )
        self.assertNotIn(DS, out["routing"]["models"])
        self.assertNotIn(MM, out["routing"]["models"])
        self.assertTrue(any("1214" in g for g in out["gaps"]))
        self.assertTrue(any("deepseek-v4.1-flash-1214" in g for g in out["gaps"]))
        no_efforts = omp_client.migrate(
            {"models": {"omp": PREFIX + F}}, self.routing(),
            config_text(), models_text(efforts=[]), clean_billing(),
        )
        for model in (DS, GLM, MM):
            self.assertNotIn(model, no_efforts["routing"]["models"])
        self.assertTrue(no_efforts["gaps"])

    def test_paid_risk_blocks_migration_and_no_fabricated_support(self):
        billing = clean_billing()
        for field, value in (
            ("funding", "wallet"),
            ("covered", False),
            ("active_wallet_use", True),
            ("paid_fallback", True),
            ("recharge_usd", 0.5),
            ("balanceUsd", 0.9306),
        ):
            with self.subTest(field=field):
                bad = {**billing, field: value}
                self.assertTrue(omp_client.payment_risks(bad))
                out = omp_client.migrate(
                    {"models": {"omp": PREFIX + DS}}, self.routing(),
                    config_text(), models_text(), bad,
                )
                self.assertNotIn(DS, out["routing"]["models"])
                self.assertNotIn(GLM, out["routing"]["models"])
                self.assertNotIn(MM, out["routing"]["models"])
                self.assertTrue(any("扣费风险" in g for g in out["gaps"]))
        self.assertTrue(omp_client.payment_risks(None))
        out = omp_client.migrate(
            {"models": {"omp": PREFIX + DS}}, self.routing(),
            config_text(), models_text(), None,
        )
        self.assertNotIn(DS, out["routing"]["models"])
        # Already verified settings are preserved, never invented.
        out = omp_client.migrate(
            {"models": {"omp": PREFIX + DS}, "od_verified": True},
            self.routing(), config_text(), models_text(), clean_billing(),
        )
        self.assertIs(out["od_verified"], True)
        self.assertEqual(out["routing"]["models"][DS]["bindings"], [PREFIX + DS])


if __name__ == "__main__":
    unittest.main()
