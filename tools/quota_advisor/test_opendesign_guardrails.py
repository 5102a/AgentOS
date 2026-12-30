"""Offline guardrails for the five OpenDesign projects. No service, key or network."""

import argparse
import sys
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import outcomes
import receipts
from opendesign_billing import WEEK, parse_preview
from plan_only import (
    EFFORTS,
    PROJECTS,
    ROLES,
    STAGES,
    Protection,
    UnlimitedProtection,
    admission,
    admit,
    scoped,
    zero_fallback,
)

SCOPE = "synthetic-scope"
OTHER = ("agent-video-studio-public", "acp-oss-public")


def iso(at):
    return datetime.fromtimestamp(at, tz=UTC).isoformat()


def preview(model, now, raw_over=None, plan_over=None, **row_over):
    generated = iso(now)
    raw = {
        "schemaVersion": 1,
        "workspaceId": SCOPE,
        "workspaceMemberId": "synthetic-member",
        "generatedAt": generated,
        "modelId": model,
        "modelCovered": True,
        "funding": "coding_plan",
        "fundingCheck": "available",
        "taskCheck": "ready",
        "codingPlan": {
            "workspaceId": SCOPE,
            "generatedAt": generated,
            "eligible": True,
            "windows": [
                {
                    "durationSeconds": WEEK,
                    "resetsAt": iso(now + WEEK - 60),
                    "remainingCredits": "99",
                    "usedCredits": "1",
                    "limitCredits": "100",
                }
            ],
        },
        "balanceUsd": "0",
        "apiWalletEnabled": False,
    }
    raw.update(raw_over or {})
    raw["codingPlan"].update(plan_over or {})
    row = dict(
        parse_preview(raw, SCOPE, model, now),
        at=now,
        ttl=120,
        tier="ultra_200",
        workspace_tag="synthetic",
    )
    row.update(row_over)
    return row


def binding(model):
    return "astergate-local/anthropic-compat/" + model


def seat(model="minimax-m4", **over):
    base = {
        "model": model,
        "binding": binding(model),
        "pool": "unlimited",
        "slot": "omp",
        "role": "primary",
        "effort": "high",
        "max_attempts": 1,
        "fallback_on": [],
    }
    base.update(over)
    return base


def proof(row, base_model, now, **over):
    fields = {
        "scope": row["scope"],
        "model": binding(base_model),
        "checked": now,
        "expires": now + 60,
        "routes": 3,
        "matched": 3,
        "api_wallet_denied": True,
        "funding": "coding_plan",
    }
    fields.update(over)
    return UnlimitedProtection(
        **fields,
        policy_version="p1",
        guard_version=1,
        wallet_enabled=False,
        workspace_tag="synthetic",
        current=lambda: True,
    )


def channel(**over):
    base = {
        "max_attempts": 1,
        "fallback_on": [],
        "retry": {"enabled": False, "maxRetries": 0},
        "modelFallback": False,
    }
    base.update(over)
    return base


class Guardrails(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time())

    def check(self, project, model="minimax-m4", seat_over=None, row=None, raw_over=None, proof_over=None, chan=None):
        row = row if row is not None else preview(model, self.now, raw_over)
        s = seat(model, **(seat_over or {}))
        return admit(
            project,
            s,
            row,
            self.now,
            proof(row, model, self.now, **(proof_over or {})),
            channel() if chan is None else chan,
        )

    def test_projects_and_whitelist(self):
        self.assertEqual(
            PROJECTS,
            (
                "AgentOS",
                "personal-skills",
                "aether-desk",
                "AgentAutomationPlatform",
                "spatial-workbench",
            ),
        )
        self.assertEqual(
            receipts.UNLIMITED,
            ("deepseek-v4.1-flash-1214", "glm-5.4", "minimax-m4"),
        )
        self.assertEqual(len(STAGES), 5)
        for model in receipts.UNLIMITED:
            self.assertIsNone(self.check("AgentOS", model))

    def test_matrix(self):
        """Five projects x primary, alternate, retry and fallback, both ways."""
        denied = {
            "kimi": {"model": "kimi-k3.2-flash-eco"},
            "no suffix": {"model": "deepseek-v4.1-flash"},
            "paid claude": {"model": "claude-haiku-5.5"},
            "paid gpt": {"model": "gpt-6-luna"},
            "paid pool": {"pool": "paid"},
            "go02": {"slot": "go02"},
            "go05": {"slot": "go05"},
            "retry": {"max_attempts": 2},
            "fallback": {"fallback_on": ["rate_limit"]},
            "effort": {"effort": "low"},
            "role": {"role": "backup"},
            "binding": {"binding": "astergate-local/anthropic-compat/deepseek-v4.1"},
            "extra": {"override": True},
        }
        cells = 0
        for index, project in enumerate(PROJECTS):
            for role in ROLES:
                model = receipts.UNLIMITED[(index + len(role)) % 3]
                with self.subTest(project=project, role=role, model=model, case="allow"):
                    self.assertIsNone(self.check(project, model, {"role": role}))
                    cells += 1
                for name, change in denied.items():
                    with self.subTest(project=project, role=role, case=name):
                        over = {"role": role}
                        if "model" in change:
                            over["model"] = change["model"]
                            over["binding"] = binding(change["model"])
                        else:
                            over["model"] = model
                            over["binding"] = binding(model)
                        over.update({k: v for k, v in change.items() if k != "model"})
                        row = preview(model, self.now)
                        reason = admit(
                            project,
                            seat(**over),
                            row,
                            self.now,
                            proof(row, model, self.now),
                            channel(),
                        )
                        self.assertIsNotNone(reason)
                        self.assertIsInstance(reason, str)
        self.assertEqual(cells, 20)

    def test_missing_field(self):
        row = preview("glm-5.4", self.now)
        for field in ("model", "binding", "pool", "slot", "role", "effort", "max_attempts", "fallback_on"):
            s = seat("glm-5.4")
            s.pop(field)
            with self.subTest(field=field):
                self.assertIsNotNone(
                    admit("AgentOS", s, row, self.now, proof(row, "glm-5.4", self.now))
                )

    def test_l2_injections(self):
        cases = {
            "proof expired": {"proof_over": {"expires": self.now}},
            "proof stale": {"proof_over": {"checked": self.now - 200}},
            "proof future": {"proof_over": {"checked": self.now + 5}},
            "matched short": {"proof_over": {"matched": 2}},
            "routes empty": {"proof_over": {"routes": 0, "matched": 0}},
            "wallet not denied": {"proof_over": {"api_wallet_denied": False}},
            "proof model": {"proof_model": binding("glm-5.4")},
            "proof scope": {"proof_over": {"scope": "other"}},
            "no proof": {"no_proof": True},
            "manual snapshot": {"row_over": {"manual": True}},
            "stale preview": {"row_at": -500},
            "wallet enabled": {"raw_over": {"apiWalletEnabled": True}},
            "wallet unknown": {"raw_over": {"apiWalletEnabled": None}},
            "funding ambiguous": {"raw_over": {"funding": "gateway"}},
            "check unknown": {"raw_over": {"fundingCheck": "unknown"}},
            "insufficient": {"raw_over": {"fundingCheck": "insufficient"}},
            "task limit": {"raw_over": {"taskCheck": "task_limit"}},
            "not covered": {"raw_over": {"modelCovered": False}},
            "not eligible": {"plan_over": {"eligible": False}},
            "suffix mismatch": {
                "model": "glm-5.4",
                "row_model": "deepseek-v4.1-flash-1214",
            },
            "preview off whitelist": {"row_model": "kimi-k3.2-flash-eco"},
        }
        for name, case in cases.items():
            with self.subTest(case=name):
                model = case.get("model", "minimax-m4")
                row = preview(
                    case.get("row_model", model),
                    self.now + case.get("row_at", 0),
                    case.get("raw_over"),
                    case.get("plan_over"),
                    **(case.get("row_over") or {}),
                )
                fields = dict(case.get("proof_over") or {})
                if "proof_model" in case:
                    fields["model"] = case["proof_model"]
                guard = None if case.get("no_proof") else proof(row, model, self.now, **fields)
                reason = admit("AgentOS", seat(model), row, self.now, guard, channel())
                self.assertIsNotNone(reason, name)

    def test_no_substitute_after_denial(self):
        row = preview("minimax-m4", self.now)
        report = admission(
            "AgentOS",
            seat("kimi-k3.2-flash-eco", binding=binding("kimi-k3.2-flash-eco")),
            row,
            self.now,
            proof(row, "minimax-m4", self.now),
        )
        self.assertEqual(report["stage"], "denied")
        self.assertFalse(report["dispatch"])
        self.assertTrue(report["scoped"])
        self.assertNotIn("alternate", report)
        self.assertNotIn("recommendation", report)

    def test_other_projects_untouched(self):
        for project in OTHER:
            self.assertFalse(scoped(project))
            for model in ("kimi-k3.2-flash-eco", "claude-haiku-5.5", "deepseek-v4.1-flash"):
                with self.subTest(project=project, model=model):
                    self.assertIsNone(
                        admit(project, seat(model, slot="go03", pool="paid"), {}, self.now)
                    )
            report = admission(project, seat("kimi-k3.2-flash-eco"), {}, self.now)
            self.assertIsNone(report["reason"])
            self.assertFalse(report["scoped"])
            self.assertFalse(report["dispatch"])

    def test_legacy_route_alone_does_not_attest_entitlement(self):
        model = "glm-5.4"
        row = preview(model, self.now)
        legacy = Protection(row["scope"], binding(model), self.now, self.now + 60,
                            1, 1, True, "coding_plan")
        reason = admit("AgentOS", seat(model), row, self.now, legacy, channel())
        self.assertIn("无限权益", reason)

    def test_channel_required(self):
        row = preview("glm-5.4", self.now)
        reason = admit(
            "AgentOS", seat("glm-5.4"), row, self.now, proof(row, "glm-5.4", self.now)
        )
        self.assertIn("channel", reason)

    def test_zero_fallback(self):
        self.assertIsNone(zero_fallback(channel()))
        for name, change in {
            "attempts": {"max_attempts": 2},
            "attempts bool": {"max_attempts": True},
            "fallback": {"fallback_on": ["rate_limit"]},
            "fallback type": {"fallback_on": None},
            "retry on": {"retry": {"enabled": True, "maxRetries": 0}},
            "retries": {"retry": {"enabled": False, "maxRetries": 1}},
            "model fallback": {"modelFallback": True},
            "model fallback none": {"modelFallback": None},
            "extra": {"allow_paid": True},
        }.items():
            with self.subTest(case=name):
                self.assertIsNotNone(zero_fallback(channel(**change)))
        for name, value in {
            "missing retry": {k: v for k, v in channel().items() if k != "retry"},
            "retry extra": channel(retry={"enabled": False, "maxRetries": 0, "backoff": 1}),
            "not a dict": None,
        }.items():
            with self.subTest(case=name):
                self.assertIsNotNone(zero_fallback(value))
        row = preview("glm-5.4", self.now)
        self.assertIsNone(
            admit("AgentOS", seat("glm-5.4"), row, self.now, proof(row, "glm-5.4", self.now), channel())
        )
        self.assertIsNotNone(
            admit(
                "AgentOS",
                seat("glm-5.4"),
                row,
                self.now,
                proof(row, "glm-5.4", self.now),
                channel(max_attempts=3),
            )
        )


class Prefixes(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time())
        self.catalog = {
            "minimax-m4": {"client": "omp", "pools": ["omp"], "efforts": []},
            "deepseek-v4.1-flash-1214": {
                "client": "omp",
                "pools": ["omp"],
                "efforts": [],
            },
            "deepseek-v4.1-flash": {"client": "omp", "pools": ["omp"], "efforts": []},
            "glm-5.4": {"client": "omp", "pools": ["omp"], "efforts": []},
        }

    def event(self, model, effort="high"):
        return {
            "event": "message_end",
            "session": "synthetic",
            "model": model,
            "effort": effort,
            "cwd": "/tmp",
            "usage": {"total_tokens": 10},
        }

    def test_strip_known_prefixes(self):
        self.assertEqual(
            receipts.bare_model("astergate-local/anthropic-compat/minimax-m4"),
            "minimax-m4",
        )
        self.assertEqual(
            receipts.bare_model("anthropic-compat/deepseek-v4.1-flash-1214"),
            "deepseek-v4.1-flash-1214",
        )
        self.assertEqual(receipts.bare_model("minimax-m4"), "minimax-m4")
        self.assertEqual(receipts.bare_model("vendor/minimax-m4"), "vendor/minimax-m4")
        self.assertEqual(receipts.bare_model(None), "")

    def test_exact_match_only(self):
        for value, expected in (
            ("astergate-local/anthropic-compat/minimax-m4", "minimax-m4"),
            ("anthropic-compat/minimax-m4", "minimax-m4"),
            ("astergate-local/deepseek-v4.1-flash", "deepseek-v4.1-flash"),
            ("vendor/minimax-m4", None),
            ("minimax-m4-1214", None),
        ):
            with self.subTest(value=value):
                _, item = receipts.normalize("omp", self.event(value), self.catalog)
                self.assertEqual(item["model"], expected)

    def test_effort_catalog(self):
        self.assertEqual(
            receipts.allowed_efforts({"client": "omp", "efforts": []}, "minimax-m4"),
            EFFORTS,
        )
        self.assertEqual(
            receipts.allowed_efforts({"client": "omp", "efforts": ["high"]}, "glm-5.4"),
            ("high",),
        )
        self.assertEqual(
            receipts.allowed_efforts({"client": "omp", "efforts": []}, "kimi-k3.2-flash"),
            (),
        )
        self.assertEqual(
            receipts.allowed_efforts({"client": "codex", "efforts": []}, "minimax-m4"),
            (),
        )

    def write(self, model, effort, models=None):
        r = {"actor": "omp", "kind": "build", "size": "medium", "result": "pending"}
        args = argparse.Namespace(
            model=model,
            pool="omp",
            effort=effort,
            size=None,
            focus=None,
            seconds=None,
            reworks=None,
            type=None,
            result=None,
            confirm_usage=False,
            week_pp=None,
            short_pp=None,
        )
        outcomes.update(r, args, {"models": models or self.catalog})
        return r

    def test_outcome_write(self):
        for model in receipts.UNLIMITED:
            for effort in EFFORTS:
                with self.subTest(model=model, effort=effort):
                    r = self.write(model, effort)
                    self.assertEqual(r["model"], model)
                    self.assertEqual(r["effort"], effort)
                    self.assertEqual(r["pool"], "omp")
                    self.assertEqual(r["model_source"], "operator")
        for prefix in ("anthropic-compat/", "astergate-local/anthropic-compat/"):
            with self.subTest(prefix=prefix):
                r = self.write(prefix + "glm-5.4", "high")
                self.assertEqual(r["model"], "glm-5.4")
        for model, effort in (
            ("minimax-m4", "low"),
            ("minimax-m4", "persistent"),
            ("kimi-k3.2-flash", "high"),
            ("deepseek-v4.1-flash-1215", "high"),
            ("vendor/minimax-m4", "high"),
            ("minimax-m4 ", "high"),
        ):
            with self.subTest(model=model, effort=effort), self.assertRaises(ValueError):
                self.write(model, effort)

    def test_outcome_write_never_fuzzy(self):
        strict = {
            k: v for k, v in self.catalog.items() if k != "deepseek-v4.1-flash"
        }
        for model in (
            "deepseek-v4.1-flash",
            "anthropic-compat/deepseek-v4.1-flash",
            "astergate-local/anthropic-compat/deepseek-v4.1-flash",
            "deepseek-v4.1-flash-1214-extra",
        ):
            with self.subTest(model=model), self.assertRaises(ValueError):
                self.write(model, "high", strict)
        self.assertEqual(
            self.write("anthropic-compat/deepseek-v4.1-flash-1214", "high", strict)[
                "model"
            ],
            "deepseek-v4.1-flash-1214",
        )


if __name__ == "__main__":
    unittest.main()
