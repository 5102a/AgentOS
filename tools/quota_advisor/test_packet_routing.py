"""Offline packet routing tests: no network, synthetic inventory and quota."""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hybrid
import jury
import main
import planning
import policy
import receipts
import test_opendesign_guardrails as g

BINDING = "astergate-local/"


def row(model, now, **over):
    base = {
        "source": "vela",
        "model": model,
        "generated": now,
        "funding": "coding_plan",
        "covered": True,
        "eligible": True,
        "check": "available",
        "task_check": "ready",
        "wallet_enabled": False,
        "guard_version": 1,
        "scope": "synthetic-scope",
        "workspace_tag": "synthetic",
        "at": now,
        "ttl": 120,
        "week": 90,
        "reset": now + 7200,
        "tier": "ultra_200",
        "windows": [{"seconds": 604800, "remaining": 900, "limit": 1000}],
    }
    base.update(over)
    return base


def proof(model, now, **over):
    fields = {
        "scope": "synthetic-scope",
        "model": BINDING + model,
        "checked": now,
        "expires": now + 60,
        "routes": 3,
        "matched": 3,
        "api_wallet_denied": True,
        "funding": "coding_plan",
    }
    fields.update(over)
    return g.UnlimitedProtection(
        **fields,
        policy_version="p1",
        guard_version=1,
        wallet_enabled=False,
        workspace_tag="synthetic",
        current=lambda: True,
    )


class PacketRouting(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.now = int(time.time())

    def build(self, omp_model="minimax-m4", agents=("codex", "agy", "omp"), author="codex"):
        now = self.now
        inv = {
            "clients": {
                "codex": {"model": hybrid.ASTRA, "matches": True, "effort": "high"},
                "agy": {"model": "gemini-4-neon-high", "matches": True, "effort": "high"},
                "omp": {"model": BINDING + omp_model, "matches": True, "channel": g.channel()},
            },
            "spaces": {
                "AgentOS": {
                    "enabled": True,
                    "agents": list(agents),
                    "read": False,
                    "root": "~/example",
                }
            },
            "roles": {
                "AgentOS": {
                    "reviewer": {"agents": list(agents), "native": False, "worktrees": []}
                }
            },
            "od_routes": {"omp": proof(omp_model, now)},
        }
        q = {
            "codex": {"week": 90, "at": now, "reset": now + 9000, "ttl": 120},
            "agy": {
                "week": 90, "short": 90, "at": now, "reset": now + 9000,
                "short_reset": now + 6000, "ttl": 120,
            },
            "omp": row(omp_model, now),
        }
        models = {}
        for m in ("minimax-m4", "glm-5.4", "deepseek-v4.1-flash-1214"):
            models[m] = {
                "client": "omp",
                "bindings": [BINDING + m],
                "pools": ["omp"],
                "scores": dict.fromkeys(hybrid.AXES, 80),
                "efforts": list(hybrid.LEVELS),
            }
        for m, c in ((hybrid.ASTRA, "codex"), ("gemini-4-neon", "agy"), ("gemini-helium", "agy")):
            models[m] = {
                "client": c,
                "bindings": [inv["clients"][c]["model"]],
                "pools": [c],
                "scores": dict.fromkeys(hybrid.AXES, 80),
                "efforts": list(hybrid.LEVELS[:3]),
            }
        profile = {"review_at": now + 9999, "models": models}
        args = main.parser().parse_args(
            [
                "route", "AgentOS", "job", "--select", "panel", "--type", "review",
                "--author", author, "--read-only-packet", "--size", "large",
                "--no-score", "--cached",
            ]
        )
        task = {"project": "AgentOS", "id": "job", "state": "active", "next": "独立审查"}
        screen = main.task_row(task, inv, q, now, args, screening=True)
        request = main.selection.spec(args)
        return args, request, task, inv, q, profile, screen

    def packet(self, **kw):
        args, request, task, inv, q, profile, screen = self.build(**kw)
        return planning.packet(args, request, task, inv, q, self.now, profile, self.root, screen)

    def test_role_intersection_keeps_authorized_omp(self):
        p = self.packet()
        self.assertEqual(p["role_intersection"], ["agy", "codex", "omp"])
        self.assertFalse(p["native"])
        self.assertFalse(p["project_read"])
        self.assertFalse(p["origin_tree_access"])
        self.assertEqual(p["tools"], [])

    def test_packet_seat_includes_non_primary_omp_model(self):
        p = self.packet(omp_model="minimax-m4", author="codex")
        models = {r["model"] for r in p["seats"]}
        self.assertIn("minimax-m4", models)
        seat = next(r for r in p["seats"] if r["model"] == "minimax-m4")
        self.assertEqual(seat["client"], "omp")
        self.assertEqual(seat["vendor"], "minimax")
        self.assertTrue(seat["packet_only"])
        self.assertFalse(seat["native_authorized"])
        self.assertFalse(seat["native"])
        self.assertFalse(seat["project_read"])
        self.assertFalse(seat["origin_tree_access"])
        self.assertEqual(seat["tools"], [])

    def test_author_vendor_set_recusal(self):
        self.assertEqual(policy.author_vendors("omp", {"clients": {"omp": {"matches": True, "model": BINDING + "glm-5.4"}}}), {"zhipu"})
        self.assertEqual(policy.author_vendors("openai,deepseek", None), {"openai", "deepseek"})
        self.assertIsNone(policy.author_vendors("openai,unknown", None))
        self.assertIsNone(policy.author_vendors("", None))
        p = self.packet(omp_model="minimax-m4", author="omp")
        self.assertEqual(p["author_vendors"], ["minimax"])
        self.assertNotIn("minimax-m4", {r["model"] for r in p["seats"]})
        # Non-author vendors sharing the omp client are not recused by name.
        self.assertTrue(all(r["vendor"] != "minimax" for r in p["seats"]))

    def test_packet_lane_separate_from_project_seats(self):
        args, request, task, inv, q, profile, screen = self.build(omp_model="minimax-m4", author="codex")
        import project_route
        review = policy.suggest(
            "review", inv, q, self.now, project="AgentOS", size=args.size,
            priority=args.priority, author=args.author, pin=args.require,
            screening=True, current=None,
        )
        review = project_route.local_fit(review, inv, {"project": "AgentOS"})
        chosen = jury.recommend(
            review, inv, q, self.now, profile, self.root, task["next"], None,
            {**request, "packet_only": True},
        )
        self.assertTrue(chosen["selected"])
        p = planning.packet(args, request, task, inv, q, self.now, profile, self.root, screen)
        self.assertTrue(p["seats"])
        self.assertFalse(p["execution_allowed"])
        self.assertNotIn("packet_lane", p)


if __name__ == "__main__":
    unittest.main()
