#!/usr/bin/env python3
"""Unit tests for the slim model-pool selector (stdlib unittest, offline)."""

import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import route as router  # noqa: E402
import run as runner  # noqa: E402
import sources  # noqa: E402


def row(week, short=None, state="有效", **extra):
    r = {"state": state, "week": week}
    if short is not None:
        r["short"] = short
    r.update(extra)
    return r


def unlimited(week=99.0, short=100.0, **extra):
    r = row(
        week,
        short,
        funding="coding_plan",
        covered=True,
        eligible=True,
        check="available",
        task_check="ready",
    )
    r.update(extra)
    return r


def snapshot(**over):
    q = {
        "codex": row(78),
        "agy": row(4.0, 60.0),
        "third": row(50.0, 100.0),
        "go02": unlimited(60.0, 100.0, short_reset=500),
        "go03": unlimited(99.0, 100.0, short_reset=100),
        "go04": unlimited(65.0, 100.0, short_reset=300),
        "go05": unlimited(62.0, 100.0, short_reset=200),
        "omp": unlimited(99.9, None),
    }
    q.update(over)
    return q


class ChainTests(unittest.TestCase):
    def test_worker_prefers_subscription_when_above_floor(self):
        chain, blocked = router.chain(role="default", size="small", q=snapshot())
        self.assertEqual(chain[0]["pool"], "codex")
        self.assertEqual(chain[0]["model"], "gpt-6-luna")
        self.assertIn("agy", blocked)

    def test_worker_reserves_20_percent_after_estimate(self):
        q = snapshot(codex=row(20.5), agy=row(5.0, 90.0))
        chain, blocked = router.chain(role="default", size="small", q=q)
        self.assertNotIn("codex", [c["pool"] for c in chain])
        self.assertIn("20", blocked["codex"])
        self.assertEqual(chain[0]["pool"], "go03")  # earliest short_reset

    def test_go_order_by_short_reset_then_week(self):
        chain, _ = router.chain(role="default", size="small", q=snapshot(codex=row(5)))
        go = list(dict.fromkeys(c["pool"] for c in chain if c["pool"].startswith("go")))
        self.assertEqual(go, ["go03", "go05", "go04", "go02"])
        self.assertEqual(chain[-1]["pool"], "omp")

    def test_bot_may_use_reserved_segment_and_third(self):
        q = snapshot(codex=row(0.5), agy=row(1.5, 60.0))
        chain, _ = router.chain(role="bot", size="medium", q=q)
        pools = [c["pool"] for c in chain]
        self.assertEqual(pools[0], "agy")
        self.assertIn("third", pools)
        self.assertEqual([c["model"] for c in chain if c["pool"] == "third"][0], "claude-opus-5-5")

    def test_third_is_bot_only(self):
        chain, blocked = router.chain(role="default", size="small", q=snapshot())
        self.assertNotIn("third", [c["pool"] for c in chain])

    def test_cross_vendor_review_excludes_author_vendor(self):
        chain, blocked = router.chain(role="review", size="medium", author="codex", q=snapshot())
        self.assertNotIn("codex", [c["pool"] for c in chain])
        self.assertIn("原厂回避", blocked["codex"])
        chain, _ = router.chain(role="review", size="medium", author="agy", q=snapshot())
        self.assertNotIn("agy", [c["pool"] for c in chain])

    def test_exclude_model_only_drops_that_model(self):
        chain, _ = router.chain(role="bot", size="medium", exclude_model="gpt-6-luna", q=snapshot())
        self.assertEqual([c["model"] for c in chain if c["pool"] == "codex"], ["gpt-5.6-luna"])

    def test_unlimited_requires_coding_plan_and_available(self):
        q = snapshot(
            codex=row(0),
            omp=unlimited(funding="wallet"),
            go02=unlimited(check="unavailable"),
            go03=unlimited(covered=False),
            go04=unlimited(task_check="blocked"),
            go05=unlimited(week=3.0),
        )
        chain, blocked = router.chain(role="default", size="small", q=q)
        self.assertEqual(chain, [])
        for p in ("omp", "go02", "go03", "go04", "go05"):
            self.assertIn(p, blocked)

    def test_wallet_flag_is_only_a_warning(self):
        q = snapshot(codex=row(0), go02=unlimited(wallet_enabled=True))
        chain, _ = router.chain(role="default", size="small", q=q)
        self.assertEqual(chain[0]["pool"], "go02")
        self.assertTrue(chain[0]["warnings"])

    def test_harness_filter_and_preference(self):
        chain, _ = router.chain(role="default", size="small", harness="omp", q=snapshot())
        self.assertTrue(chain and all(c["agent"] == "omp" for c in chain))
        chain, _ = router.chain(role="bot", size="medium", prefer_harness="codex", q=snapshot())
        self.assertEqual(chain[0]["agent"], "codex")

    def test_invalid_state_is_skipped(self):
        chain, blocked = router.chain(role="default", size="small", q=snapshot(codex=row(78, state="已过期")))
        self.assertNotIn("codex", [c["pool"] for c in chain])
        self.assertIn("已过期", blocked["codex"])


class ParserTests(unittest.TestCase):
    def test_codex_accepts_monthly_window(self):
        raw = {
            "ordinaryUsageAllowed": True,
            "rateLimits": {
                "limitId": "codex",
                "primary": {"usedPercent": 22, "windowDurationMins": 43200, "resetsAt": 1801313800},
                "secondary": None,
            },
        }
        out = sources.codex(raw)["codex"]
        self.assertEqual(out["week"], 78)
        self.assertEqual(out["reset"], 1801313800)

    def test_codex_weekly_plus_short(self):
        raw = {
            "ordinaryUsageAllowed": True,
            "rateLimits": {
                "limitId": "codex",
                "primary": {"usedPercent": 40, "windowDurationMins": 10080, "resetsAt": 1},
                "secondary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": 2},
            },
        }
        out = sources.codex(raw)["codex"]
        self.assertEqual((out["week"], out["short"], out["reset"], out["short_reset"]), (60, 90, 1, 2))

    def test_failure_classifier(self):
        self.assertEqual(runner.classify("Codex couldn't use gpt-6.3-astra."), "model_unavailable")
        self.assertEqual(runner.classify("HTTP 429 rate limited"), "rate_limited")
        self.assertEqual(runner.classify("529 overloaded"), "overload")
        self.assertIsNone(runner.classify("tests failed: assertion error"))



class GuardTests(unittest.TestCase):
    def test_notice_parse_and_apply(self):
        import tempfile
        import time as _t
        from unittest import mock

        import guard

        now = int(_t.time())
        notice = {
            "id": "msg_notice1",
            "type": "status",
            "subject": "Re: 做点事",
            "body": "质量与独立验收's turn failed: Codex couldn't use gpt-6.3-astra. Pick another model and send again. It ended without answering your handoff.",
            "created_at": _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(now + 5)),
        }
        orig = {"id": "msg_orig1", "type": "handoff", "subject": "做点事", "body": "请处理", "payload": "{}"}
        full = {**notice, "payload": '{"aboutRequest":"msg_orig1"}', "thread_id": "msg_orig1"}
        calls = []

        def fake_orca(*args):
            calls.append(tuple(args))
            if args[:2] == ("bot", "list"):
                return {"result": {"bots": [{"name": "质量与独立验收", "agent": "codex"}]}}
            if args[:2] == ("orchestration", "inbox"):
                if "--id" in args:
                    mid = args[args.index("--id") + 1]
                    return {"result": {"messages": [full if mid == "msg_notice1" else orig]}}
            return {"result": {}}

        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(guard, "ROOT", Path(d)), \
             mock.patch.object(guard, "orca", fake_orca), \
             mock.patch.object(guard, "inbox", lambda limit=200: [notice]), \
             mock.patch.object(guard, "bots", lambda: {"质量与独立验收": {"name": "质量与独立验收", "agent": "codex"}}), \
             mock.patch.object(guard.store, "states", lambda root=None: snapshot()):
            rc = guard.main(["--apply", "--quiet"])
            self.assertEqual(rc, 0)
            state = json.loads((Path(d) / "guard-state.json").read_text())
            self.assertIn("msg_notice1", state["handled"])
            self.assertEqual(state["handled"]["msg_notice1"]["from"], "gpt-6.3-astra")
            sets = [c for c in calls if c[:2] == ("bot", "set")]
            sends = [c for c in calls if c[:2] == ("orchestration", "send")]
            self.assertEqual(len(sets), 1)
            self.assertEqual(sets[0][sets[0].index("--bot") + 1], "质量与独立验收")
            self.assertEqual(len(sends), 1)
            self.assertIn("bot:质量与独立验收", sends[0])
            self.assertEqual(sends[0][sends[0].index("--subject") + 1], "做点事")
            # second run: already handled, nothing sent
            calls.clear()
            guard.main(["--apply", "--quiet"])
            self.assertEqual([c for c in calls if c[:2] == ("orchestration", "send")], [])


if __name__ == "__main__":
    unittest.main()
