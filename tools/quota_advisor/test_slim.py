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
    def test_worker_uses_any_pool_with_remaining_quota(self):
        # No 20% floor: a subscription pool with a small remainder is still usable.
        chain, blocked = router.chain(role="default", size="small", q=snapshot())
        self.assertEqual(chain[0]["pool"], "codex")
        self.assertEqual(chain[0]["model"], "gpt-6.3-astra")
        pools = [c["pool"] for c in chain]
        self.assertIn("agy", pools)  # 4% left is usable now
        self.assertNotIn("agy", blocked)

    def test_no_floor_even_below_estimate(self):
        # small estimate 1, large estimate 10: any remaining quota (> 0) is usable
        for size in ("small", "large"):
            q = snapshot(codex=row(20.5), agy=row(0.5, 0.5))
            chain, blocked = router.chain(role="default", size=size, q=q)
            self.assertIn("codex", [c["pool"] for c in chain], size)
            self.assertIn("agy", [c["pool"] for c in chain], size)
        q = snapshot(codex=row(0), agy=row(5.0, 0.0))
        chain, blocked = router.chain(role="default", size="small", q=q)
        self.assertNotIn("codex", [c["pool"] for c in chain])
        self.assertNotIn("agy", [c["pool"] for c in chain])
        self.assertIn("0", blocked["codex"])

    def test_go_order_by_short_reset_then_week(self):
        chain, _ = router.chain(role="default", size="small", q=snapshot(codex=row(5)))
        go = list(dict.fromkeys(c["pool"] for c in chain if c["pool"].startswith("go")))
        self.assertEqual(go, ["go03", "go05", "go04", "go02"])
        self.assertEqual(chain[-1]["pool"], "omp")

    def test_bot_uses_low_remainder_and_third(self):
        q = snapshot(codex=row(0.5), agy=row(1.5, 60.0))
        chain, _ = router.chain(role="bot", size="medium", q=q)
        pools = [c["pool"] for c in chain]
        self.assertEqual(pools[0], "codex")  # 0.5% left still usable, no floor
        self.assertIn("agy", pools)
        self.assertIn("third", pools)
        self.assertEqual([c["model"] for c in chain if c["pool"] == "third"][0], "claude-opus-5-5")

    def test_third_is_for_bot_and_review_only(self):
        chain, blocked = router.chain(role="default", size="small", q=snapshot())
        self.assertNotIn("third", [c["pool"] for c in chain])
        chain, _ = router.chain(role="review", size="medium", q=snapshot())
        self.assertIn("third", [c["pool"] for c in chain])
        self.assertEqual([c["model"] for c in chain if c["pool"] == "third"], ["claude-opus-5-5", "claude-sonnet-5-5"])
        chain, _ = router.chain(role="review", size="medium", q=snapshot())
        self.assertIn("third", [c["pool"] for c in chain])
        # review seats use any remaining quota too (no 20% floor)
        chain, _ = router.chain(role="review", size="medium", q=snapshot(third=row(23.0, 100.0)))
        self.assertIn("third", [c["pool"] for c in chain])
        chain, _ = router.chain(role="review", size="medium", q=snapshot(third=row(0.5, 100.0)))
        self.assertIn("third", [c["pool"] for c in chain])
        # only a zero remainder is blocked
        chain, blocked = router.chain(role="review", size="medium", q=snapshot(third=row(0.0, 100.0)))
        self.assertNotIn("third", [c["pool"] for c in chain])
        self.assertIn("0", blocked["third"])

    def test_no_author_vendor_exclusion(self):
        # 2027-01-01: cross-vendor avoidance removed; review may use any vendor.
        for author in ("codex", "agy", "omp", "claude"):
            chain, blocked = router.chain(role="review", size="medium", q=snapshot())
            pools = [c["pool"] for c in chain]
            self.assertIn("codex", pools)
            self.assertIn("agy", pools)
            self.assertIn("omp", pools)
            self.assertFalse(any("原厂" in v for v in blocked.values()), blocked)
            # the deprecated author kwarg is refused (must not silently pass)
            with self.assertRaises(TypeError):
                router.chain(role="review", size="medium", author=author, q=snapshot())

    def test_exclude_model_only_drops_that_model(self):
        # codex has a single model: excluding it drops the whole pool
        chain, blocked = router.chain(role="bot", size="medium", exclude_model="gpt-6.3-astra", q=snapshot())
        self.assertEqual([c["model"] for c in chain if c["pool"] == "codex"], [])
        self.assertIn("排除", blocked["codex"])
        # a pool with several models only loses the excluded one
        chain, _ = router.chain(role="bot", size="medium", exclude_model="gemini-4-neon", q=snapshot())
        agy = [c["model"] for c in chain if c["pool"] == "agy"]
        self.assertNotIn("gemini-4-neon", agy)
        self.assertIn("gemini-4-carbon", agy)

    def test_unlimited_requires_coding_plan_and_available(self):
        q = snapshot(
            codex=row(0),
            agy=row(0, 0),
            omp=unlimited(funding="wallet"),
            go02=unlimited(check="unavailable"),
            go03=unlimited(covered=False),
            go04=unlimited(task_check="blocked"),
            go05=unlimited(week=3.0),
        )
        chain, blocked = router.chain(role="default", size="small", q=q)
        # go05 has 3% left: no unlimited floor any more, it is usable
        self.assertEqual([c["pool"] for c in chain], ["go05", "go05"])
        for p in ("omp", "go02", "go03", "go04"):
            self.assertIn(p, blocked)
        # zero remainder is blocked
        q["go05"] = unlimited(week=0)
        q["go02"] = unlimited(short=0)
        chain, blocked = router.chain(role="default", size="small", q=q)
        self.assertEqual(chain, [])
        self.assertIn("go05", blocked)
        self.assertIn("go02", blocked)

    def test_wallet_flag_is_only_a_warning(self):
        q = snapshot(
            codex=row(0), agy=row(0), omp=unlimited(week=0), go03=unlimited(week=0),
            go04=unlimited(week=0), go05=unlimited(week=0), go02=unlimited(wallet_enabled=True),
        )
        chain, _ = router.chain(role="default", size="small", q=q)
        self.assertEqual(chain[0]["pool"], "go02")
        self.assertTrue(chain[0]["warnings"])

    def test_harness_filter_and_preference(self):
        chain, _ = router.chain(role="default", size="small", harness="omp", q=snapshot())
        self.assertTrue(chain and all(c["agent"] == "omp" for c in chain))
        chain, _ = router.chain(role="bot", size="medium", prefer_harness="codex", q=snapshot())
        self.assertEqual(chain[0]["agent"], "codex")

    def test_invalid_state_is_skipped(self):
        import time as _t

        now = int(_t.time())
        # beyond the grace window a stale reading is dropped
        chain, blocked = router.chain(
            role="default", size="small", now=now,
            q=snapshot(codex=row(78, state="已过期", at=now - 4000)),
        )
        self.assertNotIn("codex", [c["pool"] for c in chain])
        self.assertIn("已过期", blocked["codex"])
        # a brief probe failure keeps the last reading (named model, not wait)
        chain, _ = router.chain(
            role="default", size="small", now=now,
            q=snapshot(codex=row(78, state="读取失败 · 旧值停用", at=now - 60)),
        )
        codex = [c for c in chain if c["pool"] == "codex"]
        self.assertTrue(codex)
        self.assertTrue(any("陈旧" in w for w in codex[0]["warnings"]))
        # paid-overflow accounts stay strict on an unverified reading
        chain, blocked = router.chain(
            role="default", size="small", now=now,
            q=snapshot(codex=row(78, state="已过期", at=now - 60, extra_usage=True)),
        )
        self.assertNotIn("codex", [c["pool"] for c in chain])
        self.assertIn("extraUsage", blocked["codex"])
        # unlimited pools keep the last reading too
        chain, _ = router.chain(
            role="default", size="small", now=now,
            q=snapshot(codex=row(0), agy=row(0, 0),
                       omp=unlimited(99.9, None, state="读取失败 · 旧值停用", generated=now - 30)),
        )
        self.assertIn("omp", [c["pool"] for c in chain])

    def test_pinned_harness_without_quota_falls_back_to_full_chain(self):
        import io
        import tempfile
        import time as _t
        from contextlib import redirect_stdout
        from unittest import mock

        import main as m

        now = int(_t.time())
        q = snapshot(codex=row(78, at=now), agy=row(0, 0, at=now))
        with tempfile.TemporaryDirectory() as d, mock.patch.object(m, "ROOT", Path(d)), \
             mock.patch.object(m.store, "states", lambda root=None: q):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = m.main(["route", "--cached", "--json", "--type", "build", "--harness", "antigravity"])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["chain"][0]["pool"], "codex")
        self.assertTrue(any("放宽" in w for w in out["chain"][0]["warnings"]))

    def test_require_is_a_pool_pin_in_the_cli(self):
        import io
        import tempfile
        import time as _t
        from contextlib import redirect_stdout
        from unittest import mock

        import main as m

        now = int(_t.time())
        q = snapshot(codex=row(78, at=now), agy=row(60.0, 90.0, at=now))
        with tempfile.TemporaryDirectory() as d, mock.patch.object(m, "ROOT", Path(d)), \
             mock.patch.object(m.store, "states", lambda root=None: q):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = m.main(["route", "--cached", "--json", "--type", "build", "--require", "agy"])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["chain"][0]["pool"], "agy")


class SlimFixTests(unittest.TestCase):
    def test_require_matches_pool_name(self):
        q = snapshot(codex=row(78), agy=row(60.0, 90.0), omp=unlimited(99.9, None))
        chain, _ = router.chain(role="default", size="small", require="agy", q=q)
        self.assertTrue(chain)
        self.assertTrue(all(c["pool"] == "agy" for c in chain))
        chain, _ = router.chain(role="default", size="small", require="omp", q=q)
        self.assertTrue(chain)
        self.assertTrue(all(c["pool"] == "omp" for c in chain))

    def test_omp_models_are_verified_unlimited_only(self):
        models = router.POOLS["omp"]["models"]
        self.assertFalse(any("minimax" in m for m in models))
        self.assertFalse(any("kimi" in m for m in models))
        self.assertTrue(all("deepseek-v4.1-flash-1214" in m or "glm-5.4" in m for m in models))

    def test_run_literal_braces_placeholder_and_dry_run_rc(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock

        out = io.StringIO()
        with mock.patch.object(runner.store, "states", lambda root=None: snapshot()), \
             redirect_stdout(out):
            rc = runner.main(["--cached", "--dry-run", "--role", "default", "--size", "small",
                              "--", "echo", '{"a":1}', "{model}", "{effort}"])
        self.assertEqual(rc, 0)
        lines = [json.loads(x) for x in out.getvalue().strip().splitlines()]
        self.assertGreaterEqual(len(lines), 2)
        self.assertEqual(lines[0]["argv"][1], '{"a":1}')
        self.assertEqual(lines[0]["argv"][2], "gpt-6.3-astra")
        self.assertEqual(lines[0]["argv"][3], "high")
        self.assertEqual(lines[1]["candidate"]["pool"], "agy")
        self.assertEqual(lines[1]["candidate"]["model"], "gemini-4-neon")

    def test_run_harness_filter_is_applied(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock

        out = io.StringIO()
        with mock.patch.object(runner.store, "states", lambda root=None: snapshot(codex=row(5), agy=row(5.0, 50.0))), \
             redirect_stdout(out):
            rc = runner.main(["--cached", "--dry-run", "--role", "default", "--size", "small",
                              "--harness", "omp", "--", "echo", "{pool}"])
        self.assertEqual(rc, 0)
        lines = [json.loads(x) for x in out.getvalue().strip().splitlines()]
        self.assertTrue(lines)
        self.assertTrue(all(l["candidate"]["agent"] == "omp" for l in lines))

    def test_feedback_records_flags(self):
        import tempfile
        from unittest import mock

        import main as m

        with tempfile.TemporaryDirectory() as d, mock.patch.object(m, "ROOT", Path(d)):
            rc = m.main(["feedback", "proj", "task1", "--result", "pass", "--model", "gpt-6-luna",
                         "--effort", "high", "--pool", "codex", "--type", "build", "--reworks", "0"])
            self.assertEqual(rc, 0)
            rec = json.loads((Path(d) / "outcomes.jsonl").read_text().strip())
        self.assertEqual((rec["project"], rec["task"], rec["result"], rec["model"], rec["pool"]), ("proj", "task1", "pass", "gpt-6-luna", "codex"))
        self.assertEqual(rec["reworks"], "0")

    def test_paused_tick_skips_guard_and_keeps_heartbeat(self):
        import tempfile
        from unittest import mock

        import main as m

        with tempfile.TemporaryDirectory() as d, mock.patch.object(m, "ROOT", Path(d)), \
             mock.patch.object(m.store, "refresh", lambda *a, **k: (_ for _ in ()).throw(AssertionError("refresh called while paused"))), \
             mock.patch.object(m.store, "states", lambda root=None: {}):
            (Path(d) / "paused").write_text("paused")
            rc = m.main(["quota", "--tick"])
            self.assertEqual(rc, 0)
            tick = json.loads((Path(d) / "tick-state.json").read_text())
        self.assertEqual(tick["guard"], "paused")
        self.assertIn("at", tick)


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
        self.assertEqual(out["window"], "month")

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

class GuardWorkerTests(unittest.TestCase):
    def _run(self, messages, show_state, bots_map, fake_extra=None, fake_chats=None, state_pre=None, fail=None):
        import tempfile
        import time as _t
        from unittest import mock

        import guard

        calls = []
        fake_chats = fake_chats or {}

        def fake_orca(*args):
            calls.append(tuple(args))
            if fail:
                why = fail(args)
                if why:
                    raise RuntimeError(why)
            if args[:2] == ("orchestration", "worker-show"):
                return {"result": show_state}
            if args[:2] == ("orchestration", "worker-start"):
                return {"result": {"dispatchId": "ctx_new1"}}
            if args[:2] == ("orchestration", "worker-stop"):
                return {"result": {"dispatchId": "ctx_stopped", "state": "stopped"}}
            if args[:2] == ("orchestration", "send"):
                return {"result": {"messageId": "msg_sent1"}}
            if args[:2] == ("bot", "set"):
                return {"result": {}}
            if args[:2] == ("bot", "chats") and "close" not in args:
                name = args[args.index("--bot") + 1]
                return {"result": {"chats": fake_chats.get(name, [])}}
            if args[:2] == ("bot", "chats") and "close" in args:
                return {"result": {}}
            if args[:2] == ("account", "list"):
                return {"result": {"activeAccountId": "agy-active"}}
            if args[:2] == ("orchestration", "inbox"):
                if "--id" in args:
                    return {"result": {"messages": [fake_extra.get(args[args.index("--id") + 1])] if fake_extra else []}}
            if args[:2] == ("bot", "list"):
                return {"result": {"bots": bots_map}}
            return {"result": {}}

        d = tempfile.mkdtemp()
        if state_pre:
            (Path(d) / "guard-state.json").write_text(json.dumps(state_pre))
        with mock.patch.object(guard, "ROOT", Path(d)), \
             mock.patch.object(guard, "orca", fake_orca), \
             mock.patch.object(guard, "inbox", lambda limit=200: messages), \
             mock.patch.object(guard, "bots", lambda: {b["name"]: b for b in bots_map}), \
             mock.patch.object(guard.store, "states", lambda root=None: snapshot()):
            rc = guard.main(["--apply", "--quiet"])
            state = json.loads((Path(d) / "guard-state.json").read_text())
        return rc, calls, state

    def test_worker_escalation_retries_with_next_model(self):
        import time as _t

        now = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(int(_t.time()) + 5))
        err = 'Internal error: Provider request failed: 404 {"error":{"code":"model_not_found","message":"requested model is not available"}}'
        msg = {
            "id": "msg_esc1", "type": "escalation", "subject": "Worker stopped on an error without reporting",
            "from": "structworker_x", "to": "run:run_x", "created_at": now,
            "body": 'Worker structworker_x hit an error while running task "t" (task_t1).\nError: ' + err,
        }
        full = {**msg, "payload": json.dumps({
            "taskId": "task_t1", "dispatchId": "ctx_bad1", "agent": "omp", "turnOutcome": "failure", "error": err,
        })}
        show = {
            "dispatchId": "ctx_bad1", "taskId": "task_t1", "runId": "run_x", "state": "stopped",
            "liveness": "exited", "terminalState": "released",
            "settings": {"configured": {"model": "astergate-local/anthropic-compat/kimi-k3.2-flash-eco", "effort": "high"}},
        }
        rc, calls, state = self._run([msg], show, [], {"msg_esc1": full})
        self.assertEqual(rc, 0)
        starts = [c for c in calls if c[:2] == ("orchestration", "worker-start")]
        self.assertEqual(len(starts), 1)
        a = starts[0]
        self.assertIn("--retry-of", a)
        self.assertEqual(a[a.index("--retry-of") + 1], "ctx_bad1")
        self.assertEqual(a[a.index("--task") + 1], "task_t1")
        self.assertEqual(a[a.index("--run") + 1], "run_x")
        self.assertIn("--environment", a)
        self.assertIn("local", a)
        # failed model is excluded; codex is the first eligible worker candidate here
        self.assertEqual(a[a.index("--agent") + 1], "codex")
        self.assertEqual(a[a.index("--model") + 1], "gpt-6.3-astra")
        self.assertIn("msg_esc1", state["handled"])
        self.assertEqual(state["worker_retries"]["task_t1"][0]["to_dispatch"], "ctx_new1")

    def test_worker_safety_stop_and_live_are_skipped(self):
        import time as _t

        now = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(int(_t.time()) + 5))
        err = "Codex stopped this response after a safety check. Review your request and send again."
        msg = {
            "id": "msg_esc2", "type": "escalation", "subject": "Worker failed on an error",
            "created_at": now, "body": "Error: " + err,
        }
        full = {**msg, "payload": json.dumps({
            "taskId": "task_t2", "dispatchId": "ctx_bad2", "agent": "codex",
            "failureKind": "providerSafetyStopped", "error": err,
        })}
        show = {"dispatchId": "ctx_bad2", "state": "failed", "liveness": "exited", "terminalState": "released",
                "settings": {"configured": {"model": "gpt-6-luna"}}, "runId": "run_x"}
        rc, calls, state = self._run([msg], show, [], {"msg_esc2": full})
        self.assertEqual([c for c in calls if c[:2] == ("orchestration", "worker-start")], [])
        self.assertNotIn("msg_esc2", state["handled"])

        # a worker that is still running is not touched
        msg2 = {**msg, "id": "msg_esc3", "subject": "Worker stopped on an error without reporting"}
        full2 = {**full, "id": "msg_esc3", "payload": json.dumps({
            "taskId": "task_t3", "dispatchId": "ctx_bad3", "agent": "omp", "error": "Provider request failed: 503 no eligible upstream account is currently available",
        })}
        show2 = {"dispatchId": "ctx_bad3", "state": "running", "liveness": "running", "terminalState": "active",
                 "settings": {"configured": {"model": "astergate-local/anthropic-compat/deepseek-v4.1-flash-1214"}}, "runId": "run_x"}
        rc, calls, state = self._run([msg2], show2, [], {"msg_esc3": full2})
        self.assertEqual([c for c in calls if c[:2] == ("orchestration", "worker-start")], [])

    def test_usage_limit_bot_switches_harness(self):
        import time as _t

        now = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(int(_t.time()) + 5))
        notice = {
            "id": "msg_notice2", "type": "status", "subject": "Re: 帮忙",
            "body": "内容运营与增长's turn failed: Antigravity hit its usage limit. Your handoff hasn't been handled yet; 内容运营与增长 continues on its own when the limit resets, so don't redo it.",
            "created_at": now,
        }
        full = {**notice, "payload": '{"botRequestNotice":"msg_orig2"}', "thread_id": "msg_orig2"}
        orig = {"id": "msg_orig2", "type": "handoff", "subject": "帮忙", "body": "请处理"}
        rc, calls, state = self._run([notice], {}, [{"name": "内容运营与增长", "agent": "antigravity"}],
                                     {"msg_notice2": full, "msg_orig2": orig})
        sets = [c for c in calls if c[:2] == ("bot", "set")]
        sends = [c for c in calls if c[:2] == ("orchestration", "send")]
        self.assertEqual(len(sets), 1)
        self.assertEqual(len(sends), 1)
        # a different harness (codex) comes first, and the message goes to a NEW chat
        chosen_agent = sets[0][sets[0].index("--agent") + 1]
        self.assertNotEqual(chosen_agent, "antigravity")
        self.assertEqual(sends[0][sends[0].index("--chat") + 1], "new")
        self.assertEqual(state["handled"]["msg_notice2"]["kind"], "bot")

    def test_worker_usage_limit_hands_off_immediately(self):
        import time as _t

        now = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(int(_t.time()) + 5))
        msg = {
            "id": "msg_quota1", "type": "escalation", "subject": "Worker hit its usage limit",
            "created_at": now, "body": "Error: The worker reached its usage limit.",
        }
        full = {**msg, "payload": json.dumps({
            "taskId": "task_q1", "dispatchId": "ctx_q1", "agent": "antigravity",
            "failureKind": "usageLimitReached", "error": "The worker reached its usage limit.",
            "resetsAt": "2099-01-06T15:41:40.321Z", "continuesAt": "2099-01-01T01:02:42.801Z",
            "orcaContinues": True,
        })}
        show = {
            "dispatchId": "ctx_q1", "taskId": "task_q1", "runId": "run_q", "state": "ready",
            "liveness": "live", "activity": "idle", "terminalState": "active",
            "settings": {"configured": {"model": "claude-opus-5-5", "effort": "high"}},
        }
        rc, calls, state = self._run([msg], show, [], {"msg_quota1": full})
        self.assertEqual(rc, 0)
        stops = [c for c in calls if c[:2] == ("orchestration", "worker-stop")]
        starts = [c for c in calls if c[:2] == ("orchestration", "worker-start")]
        self.assertEqual(len(stops), 1)
        self.assertEqual(len(starts), 1)
        self.assertLess(calls.index(stops[0]), calls.index(starts[0]))
        a = starts[0]
        self.assertEqual(a[a.index("--retry-of") + 1], "ctx_q1")
        self.assertEqual(a[a.index("--task") + 1], "task_q1")
        self.assertEqual(a[a.index("--agent") + 1], "codex")
        self.assertEqual(a[a.index("--model") + 1], "gpt-6.3-astra")
        self.assertEqual(state["handled"]["msg_quota1"]["kind"], "worker_quota")
        rec = state["worker_retries"]["task_q1"][0]
        self.assertEqual(rec["from_pool"], "third")
        self.assertEqual(rec["from_account"], "agy-active")
        self.assertEqual(rec["to_pool"], "codex")

    def test_worker_quota_second_hop_excludes_first_hop_and_ignores_retry_cap(self):
        import time as _t

        now = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(int(_t.time()) + 5))
        msg = {
            "id": "msg_quota2", "type": "escalation", "subject": "Worker hit its usage limit",
            "created_at": now, "body": "Error: The worker reached its usage limit.",
        }
        full = {**msg, "payload": json.dumps({
            "taskId": "task_q2", "dispatchId": "ctx_q2", "agent": "codex",
            "failureKind": "usageLimitReached", "error": "The worker reached its usage limit.",
            "resetsAt": "2099-01-06T15:41:40.321Z", "continuesAt": "2099-01-01T01:02:42.801Z",
            "orcaContinues": True,
        })}
        show = {
            "dispatchId": "ctx_q2", "taskId": "task_q2", "runId": "run_q", "state": "failed",
            "liveness": "exited", "terminalState": "released",
            "settings": {"configured": {"model": "gpt-6.3-astra", "effort": "high"}},
        }
        pre = {
            "since": 1, "chat_since": int(_t.time()) + 3600,
            "worker_retries": {"task_q2": [
                {"at": 1, "to_pool": "codex", "to_model": "gpt-6.3-astra", "to_account": None},
                {"at": 2, "to_pool": "codex", "to_model": "gpt-6.3-astra", "to_account": None},
            ]},
        }
        rc, calls, state = self._run([msg], show, [], {"msg_quota2": full}, state_pre=pre)
        starts = [c for c in calls if c[:2] == ("orchestration", "worker-start")]
        self.assertEqual(len(starts), 1)
        a = starts[0]
        # codex already tried -> next pool (antigravity) immediately, no retry cap
        self.assertEqual(a[a.index("--agent") + 1], "antigravity")
        self.assertEqual(a[a.index("--model") + 1], "gemini-4-neon")
        self.assertEqual(state["handled"]["msg_quota2"]["kind"], "worker_quota")

    def test_silent_failed_chat_hands_off_to_new_chat(self):
        import time as _t

        now_ms = int(_t.time() * 1000)
        chat = {
            "id": "chat-fail-1", "title": "复工任务", "lastActivityAt": now_ms, "home": False,
            "lastAsked": "原请求内容", "lastSaid": None, "closed": False,
            "lastTurn": {"state": "settled", "at": now_ms + 5000, "outcome": "failure"},
        }
        bot = {"name": "内容运营与增长", "agent": "antigravity"}
        rc, calls, state = self._run([], {}, [bot], {}, fake_chats={"内容运营与增长": [chat]})
        self.assertEqual(rc, 0)
        sets = [c for c in calls if c[:2] == ("bot", "set")]
        sends = [c for c in calls if c[:2] == ("orchestration", "send")]
        closes = [c for c in calls if c[:3] == ("bot", "chats", "close")]
        self.assertEqual(len(sets), 1)
        self.assertEqual(sets[0][sets[0].index("--agent") + 1], "codex")
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0][sends[0].index("--chat") + 1], "new")
        self.assertIn("原请求内容", sends[0][sends[0].index("--body") + 1])
        self.assertEqual(len(closes), 1)
        self.assertIn("chat-fail-1", closes[0])
        key = [k for k in state["handled"] if k.startswith("chat:内容运营与增长:chat-fail-1:")]
        self.assertEqual(len(key), 1)
        self.assertEqual(state["handled"][key[0]]["kind"], "bot_chat")

    def test_silent_failed_chat_with_error_text_is_handed_off(self):
        import time as _t

        now_ms = int(_t.time() * 1000)
        chat = {
            "id": "chat-err-1", "title": "配额巡检", "home": False, "lastAsked": "执行配额巡检",
            "lastSaid": "API Error: 503 upstream attempt budget is exhausted. This is a server-side issue.",
            "closed": False,
            "lastTurn": {"state": "settled", "at": now_ms + 5000, "outcome": "failure"},
        }
        bot = {"name": "内容运营与增长", "agent": "antigravity"}
        rc, calls, state = self._run([], {}, [bot], {}, fake_chats={"内容运营与增长": [chat]})
        sends = [c for c in calls if c[:2] == ("orchestration", "send")]
        self.assertEqual(len(sends), 1)
        self.assertIn("执行配额巡检", sends[0][sends[0].index("--body") + 1])

    def test_real_answer_is_not_treated_as_error_text(self):
        import time as _t

        import guard

        self.assertTrue(guard._error_only(None))
        self.assertTrue(guard._error_only(""))
        self.assertTrue(guard._error_only('503 {"error":{"code":"upstream_error","message":"upstream attempt budget is exhausted"}}'))
        self.assertTrue(guard._error_only("API Error: 503 upstream attempt budget is exhausted."))
        self.assertTrue(guard._error_only("Claude hit its usage limit. Resets at 10:00."))
        self.assertFalse(guard._error_only("已完成巡检，全绿。"))
        self.assertFalse(guard._error_only("遇到 503 后已重试成功：\n- 第一项"))
        now_ms = int(_t.time() * 1000)
        chat = {
            "id": "chat-ok-1", "title": "已答复", "home": False, "lastAsked": "原请求",
            "lastSaid": "已办完，结果见交付项。", "closed": False,
            "lastTurn": {"state": "settled", "at": now_ms + 5000, "outcome": "failure"},
        }
        bot = {"name": "内容运营与增长", "agent": "antigravity"}
        rc, calls, state = self._run([], {}, [bot], {}, fake_chats={"内容运营与增长": [chat]})
        self.assertEqual([c for c in calls if c[:2] in (("bot", "set"), ("orchestration", "send"))], [])

    def test_self_bot_silent_failure_is_handed_off(self):
        import time as _t

        now_ms = int(_t.time() * 1000)
        chat = {
            "id": "chat-self-1", "title": "本人请求", "home": False, "lastAsked": "帮我核对模型池",
            "lastSaid": None, "closed": False,
            "lastTurn": {"state": "settled", "at": now_ms + 5000, "outcome": "failure"},
        }
        bot = {"name": "首席助理", "agent": "claude", "self": True}
        rc, calls, state = self._run([], {}, [bot], {}, fake_chats={"首席助理": [chat]})
        sends = [c for c in calls if c[:2] == ("orchestration", "send")]
        self.assertEqual(len(sends), 1)
        self.assertIn("帮我核对模型池", sends[0][sends[0].index("--body") + 1])
        sets = [c for c in calls if c[:2] == ("bot", "set")]
        self.assertEqual(len(sets), 1)
        self.assertEqual(sets[0][sets[0].index("--bot") + 1], "首席助理")

    def test_old_silent_failure_before_watch_start_is_ignored(self):
        import time as _t

        now_ms = int(_t.time() * 1000)
        chat = {
            "id": "chat-fail-old", "title": "旧会话", "home": False, "lastAsked": "旧请求",
            "lastSaid": None, "closed": False,
            "lastTurn": {"state": "settled", "at": now_ms - 3600_000, "outcome": "failure"},
        }
        bot = {"name": "内容运营与增长", "agent": "antigravity"}
        rc, calls, state = self._run([], {}, [bot], {}, fake_chats={"内容运营与增长": [chat]})
        self.assertEqual([c for c in calls if c[:2] in (("bot", "set"), ("orchestration", "send"))], [])
        self.assertEqual(state["handled"], {})

    def test_foreign_run_worker_notice_is_skipped_not_retried_forever(self):
        import time as _t

        now = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(int(_t.time()) + 5))
        err = 'Internal error: Provider request failed: 503 no eligible upstream account is currently available'
        msg = {
            "id": "msg_esc_foreign", "type": "escalation", "subject": "Worker stopped on an error without reporting",
            "created_at": now, "body": "Error: " + err,
        }
        full = {**msg, "payload": json.dumps({
            "taskId": "task_foreign", "dispatchId": "ctx_foreign", "agent": "omp", "error": err,
        })}
        show = {"dispatchId": "ctx_foreign", "taskId": "task_foreign", "runId": "run_other", "state": "stopped",
                "liveness": "exited", "terminalState": "released",
                "settings": {"configured": {"model": "astergate-local/anthropic-compat/kimi-k3.2-flash-eco"}}}

        def fail(args):
            if args[:2] == ("orchestration", "worker-start"):
                return "consumer_fenced: This caller coordinates Run run_mine, not run_other"
            return None

        rc, calls, state = self._run([msg], show, [], {"msg_esc_foreign": full}, fail=fail)
        self.assertEqual(rc, 0)
        self.assertEqual(state.get("worker_retries") or {}, {})
        self.assertEqual(state.get("apply_failures") or {}, {})
        self.assertEqual(state["handled"]["msg_esc_foreign"]["skipped"], "foreign_run")
        self.assertIn("consumer_fenced", state["handled"]["msg_esc_foreign"]["error"])
        # a second run must not try it again
        rc2, calls2, state2 = self._run([msg], show, [], {"msg_esc_foreign": full}, fail=fail, state_pre=state)
        self.assertEqual([c for c in calls2 if c[:2] == ("orchestration", "worker-start")], [])

    def test_repeated_apply_failure_is_capped_and_skipped(self):
        import time as _t

        now = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(int(_t.time()) + 5))
        err = 'Internal error: Provider request failed: 503 no eligible upstream account is currently available'
        msg = {
            "id": "msg_esc_flaky", "type": "escalation", "subject": "Worker stopped on an error without reporting",
            "created_at": now, "body": "Error: " + err,
        }
        full = {**msg, "payload": json.dumps({
            "taskId": "task_flaky", "dispatchId": "ctx_flaky", "agent": "omp", "error": err,
        })}
        show = {"dispatchId": "ctx_flaky", "taskId": "task_flaky", "runId": "run_x", "state": "stopped",
                "liveness": "exited", "terminalState": "released",
                "settings": {"configured": {"model": "astergate-local/anthropic-compat/kimi-k3.2-flash-eco"}}}

        def fail(args):
            if args[:2] == ("orchestration", "worker-start"):
                return "boom: transient gateway error"
            return None

        state = None
        for _ in range(5):
            rc, calls, state = self._run([msg], show, [], {"msg_esc_flaky": full}, fail=fail, state_pre=state)
        self.assertEqual(state["handled"]["msg_esc_flaky"]["skipped"], "apply_failed")
        self.assertIn("boom", state["handled"]["msg_esc_flaky"]["error"])
        self.assertNotIn("msg_esc_flaky", state.get("apply_failures", {}))

    def test_silent_chat_uses_full_original_text(self):
        import time as _t
        from unittest import mock

        import guard

        now_ms = int(_t.time() * 1000)
        chat = {
            "id": "chat-fail-full", "title": "复查", "home": False,
            "lastAsked": "复查 personal-skills 四个已变基待终验切片（G05b 7a154778d37c、G41 f7b1e2325bef、G61 166988e12a6d、G62 525d8be5df84）。先用 agentos route --type review --author omp 查 Codex/Antigravity 评审额度是否达准入线；获准则按 /Users/linchao/Libra",
            "lastSaid": None, "closed": False,
            "lastTurn": {"state": "settled", "at": now_ms + 5000, "outcome": "failure"},
        }
        bot = {"name": "内容运营与增长", "agent": "antigravity"}
        full = chat["lastAsked"] + " 后续正文完整结束。"
        rc, calls, state = self._run([], {}, [bot], {}, fake_chats={"内容运营与增长": [chat]})
        sends = [c for c in calls if c[:2] == ("orchestration", "send")]
        self.assertEqual(len(sends), 1)
        self.assertIn("复查 personal-skills", sends[0][sends[0].index("--body") + 1])
        # full_asked falls back to lastAsked when there is no journal row
        self.assertEqual(guard.full_asked("nope", "fallback"), "fallback")
        with mock.patch.object(guard, "ORCA_DB", Path("/nonexistent/agent-session-domain.db")):
            self.assertEqual(guard.full_asked("nope", "fallback"), "fallback")
        # with a journal answer it returns the full text
        with mock.patch.object(guard, "full_asked", lambda cid, last: full if cid == chat["id"] else last):
            rc, calls, state = self._run([], {}, [bot], {}, fake_chats={"内容运营与增长": [chat]})
        sends = [c for c in calls if c[:2] == ("orchestration", "send")]
        self.assertEqual(len(sends), 1)
        self.assertIn("后续正文完整结束", sends[0][sends[0].index("--body") + 1])



class GuardLiveWorkerTests(unittest.TestCase):
    def test_live_failed_worker_is_stopped_then_retried(self):
        import tempfile
        import time as _t
        from unittest import mock

        import guard

        now = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(int(_t.time()) + 5))
        err = 'Internal error: Provider request failed: 404 {"error":{"code":"model_not_found","message":"requested model is not available"}}'
        msg = {
            "id": "msg_esc9", "type": "escalation", "subject": "Worker stopped on an error without reporting",
            "created_at": now, "body": "Error: " + err,
        }
        full = {**msg, "payload": json.dumps({
            "taskId": "task_live", "dispatchId": "ctx_live", "agent": "omp", "error": err,
        })}
        calls = []

        def fake_orca(*args):
            calls.append(tuple(args))
            if args[:2] == ("orchestration", "worker-show"):
                return {"result": {"dispatchId": "ctx_live", "taskId": "task_live", "runId": "run_l", "state": "ready",
                                   "liveness": "live", "activity": "idle", "terminalState": "active",
                                   "settings": {"configured": {"model": "astergate-local/anthropic-compat/kimi-k3.2-flash-eco"}}}}
            if args[:2] == ("orchestration", "worker-stop"):
                return {"result": {"dispatchId": "ctx_live", "state": "stopped"}}
            if args[:2] == ("orchestration", "worker-start"):
                return {"result": {"dispatchId": "ctx_new2"}}
            if args[:2] == ("orchestration", "inbox"):
                if "--id" in args:
                    return {"result": {"messages": [full]}}
            return {"result": {}}

        d = tempfile.mkdtemp()
        with mock.patch.object(guard, "ROOT", Path(d)), \
             mock.patch.object(guard, "orca", fake_orca), \
             mock.patch.object(guard, "inbox", lambda limit=200: [msg]), \
             mock.patch.object(guard.store, "states", lambda root=None: snapshot()):
            rc = guard.main(["--apply", "--quiet"])
            state = json.loads((Path(d) / "guard-state.json").read_text())
        self.assertEqual(rc, 0)
        stops = [c for c in calls if c[:2] == ("orchestration", "worker-stop")]
        starts = [c for c in calls if c[:2] == ("orchestration", "worker-start")]
        self.assertEqual(len(stops), 1)
        self.assertEqual(len(starts), 1)
        self.assertIn("ctx_live", stops[0])
        self.assertEqual(state["handled"]["msg_esc9"]["new_dispatch"], "ctx_new2")


class WatchdogTests(unittest.TestCase):
    def _autos(self, now, ok=True, disabled=False):
        return [
            {"name": "全组织报错会话与失败自动化自愈守卫", "enabled": not disabled,
             "lastRunAt": (now - (120 if ok else 3600)) * 1000},
            {"name": "本机算力资源预警事件触发器", "enabled": True, "lastRunAt": (now - 60) * 1000},
            {"name": "每3小时配额耗尽检测与无限池兜底交接", "enabled": True, "lastRunAt": (now - 3600) * 1000},
        ]

    def test_healthy_is_quiet(self):
        import tempfile
        import watchdog

        now = 1800000000
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "tick-state.json").write_text(json.dumps({"at": now - 100, "guard": "ok"}))
            got = []
            alerts = watchdog.run(d, now, notify_fn=got.append, get_automations=lambda: self._autos(now))
            self.assertEqual(alerts, [])
            self.assertEqual(got, [])

    def test_stale_tick_and_orca_down_alert_once(self):
        import tempfile
        import watchdog

        now = 1800000000
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "tick-state.json").write_text(json.dumps({"at": now - 700, "guard": "ok"}))

            def down():
                raise RuntimeError("connection refused")

            got = []
            alerts = watchdog.run(d, now, notify_fn=got.append, get_automations=down)
            kinds = sorted(a["kind"] for a in alerts)
            self.assertEqual(kinds, ["orca_unreachable", "tick_stalled"])
            self.assertEqual(len(got), 1)
            # same alerts again inside the renotify window: no second notification
            watchdog.run(d, now + 60, notify_fn=got.append, get_automations=down)
            self.assertEqual(len(got), 1)

    def test_guard_error_and_disabled_automation(self):
        import tempfile
        import watchdog

        now = 1800000000
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "tick-state.json").write_text(json.dumps({"at": now - 10, "guard": "error"}))
            alerts = watchdog.run(d, now, notify_fn=lambda t: None,
                                  get_automations=lambda: self._autos(now, ok=False, disabled=True))
            kinds = sorted(a["kind"] for a in alerts)
            # a disabled automation is reported as disabled; the rest are still fresh
            self.assertEqual(kinds, ["automation_disabled", "guard_error"])

    def test_missing_heartbeat(self):
        import tempfile
        import watchdog

        now = 1800000000
        with tempfile.TemporaryDirectory() as d:
            alerts = watchdog.run(d, now, notify_fn=lambda t: None, get_automations=lambda: self._autos(now))
            self.assertEqual([a["kind"] for a in alerts], ["tick_stalled"])


def account_payload(now=None, cx_active="system", ag_active="agy-b"):
    """Mirror of `orca account list --json` (codex system free monthly + managed Pro weekly,
    three antigravity accounts, only the active one freshly read)."""
    import time as _t

    now = now or int(_t.time())
    return {
        "result": {
            "codex": {
                "accounts": [
                    {"id": "cx-pro", "email": "linchao.5102@bytedance.com", "workspaceLabel": "Personal (Pro)"},
                ],
                "activeAccountId": None if cx_active == "system" else cx_active,
                "systemDefault": {"hasAuth": True, "email": "lc5102a@hotmail.com"},
            },
            "antigravity": {
                "accounts": [
                    {"id": "agy-a", "email": "1015355299@qq.com"},
                    {"id": "agy-h", "email": "lc5102a@hotmail.com"},
                    {"id": "agy-b", "email": "bshkxa@gmail.com"},
                ],
                "activeAccountId": ag_active,
                "selectedAccountId": ag_active,
            },
            "rateLimits": {
                "codex": {
                    "session": {"usedPercent": 74, "windowMinutes": 43200, "resetsAt": (now + 30 * 86400) * 1000},
                    "weekly": None,
                    "monthly": None,
                    "planType": "free",
                    "updatedAt": now * 1000,
                    "status": "ok",
                    "error": None,
                },
                "inactiveCodexAccounts": [
                    {
                        "accountId": "cx-pro",
                        "rateLimits": {
                            "session": None,
                            "weekly": {"usedPercent": 100, "windowMinutes": 10080, "resetsAt": (now + 5 * 86400) * 1000},
                            "monthly": None,
                            "extraUsage": {"balance": 13095.4, "unit": "credits", "enabled": True},
                            "planType": "pro",
                            "updatedAt": now * 1000,
                            "status": "ok",
                            "error": None,
                        },
                    }
                ],
                "antigravity": {
                    "buckets": [
                        {"id": "gemini-weekly", "usedPercent": 100, "windowMinutes": 10080, "resetsAt": (now + 5 * 86400) * 1000},
                        {"id": "3p-weekly", "usedPercent": 96, "windowMinutes": 10080, "resetsAt": (now + 6 * 86400) * 1000},
                        {"id": "3p-5h", "usedPercent": 91, "windowMinutes": 300, "resetsAt": (now + 4 * 3600) * 1000},
                    ],
                    "updatedAt": now * 1000,
                    "status": "ok",
                    "error": None,
                },
                "antigravityAccounts": [
                    {
                        "accountId": "agy-a", "email": "1015355299@qq.com", "active": False,
                        "rateLimits": {
                            "buckets": [
                                {"id": "gemini-weekly", "usedPercent": 99, "windowMinutes": 10080, "resetsAt": (now + 3 * 86400) * 1000},
                                {"id": "gemini-5h", "usedPercent": 0, "windowMinutes": 300, "resetsAt": (now - 3600) * 1000},
                                {"id": "3p-weekly", "usedPercent": 4, "windowMinutes": 10080, "resetsAt": (now + 3 * 86400) * 1000},
                                {"id": "3p-5h", "usedPercent": 3, "windowMinutes": 300, "resetsAt": None},
                            ],
                            "updatedAt": (now - 26 * 3600) * 1000, "status": "ok", "error": None,
                        },
                    },
                    {
                        "accountId": "agy-h", "email": "lc5102a@hotmail.com", "active": False,
                        "rateLimits": {
                            "buckets": [
                                {"id": "gemini-weekly", "usedPercent": 100, "windowMinutes": 10080, "resetsAt": (now + 5 * 86400) * 1000},
                                {"id": "3p-weekly", "usedPercent": 50, "windowMinutes": 10080, "resetsAt": (now + 6 * 86400) * 1000},
                            ],
                            "updatedAt": (now - 13 * 3600) * 1000, "status": "ok", "error": None,
                        },
                    },
                    {
                        "accountId": "agy-b", "email": "bshkxa@gmail.com", "active": True,
                        "rateLimits": {
                            "buckets": [
                                {"id": "gemini-weekly", "usedPercent": 100, "windowMinutes": 10080, "resetsAt": (now + 5 * 86400) * 1000},
                                {"id": "3p-weekly", "usedPercent": 96, "windowMinutes": 10080, "resetsAt": (now + 6 * 86400) * 1000},
                                {"id": "3p-5h", "usedPercent": 91, "windowMinutes": 300, "resetsAt": (now + 4 * 3600) * 1000},
                            ],
                            "updatedAt": now * 1000, "status": "ok", "error": None,
                        },
                    },
                ],
            },
        }
    }


class AccountTests(unittest.TestCase):
    def setUp(self):
        from unittest import mock

        # Model lists come from the real codex models_cache.json files; pin them off
        # here so the account fixtures are deterministic. The per-account model
        # filter has its own test below.
        self._patch = mock.patch.object(sources, "_codex_models", lambda account_id: None)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    def test_codex_only_gpt63_astra_and_per_account_models(self):
        from unittest import mock

        models = {"system": ["gpt-6-luna", "gpt-5.6-luna"], "cx-pro": ["gpt-6.3-astra", "gpt-6-luna"]}
        import time as _t

        now = int(_t.time())
        with mock.patch.object(sources, "_codex_models", lambda aid: models.get(aid)):
            data = sources.account_rows(account_payload(now=now))
        accts = [{**a, "state": sources.status(a, now)} for a in data["codex"]["accounts"]]
        for a in accts:
            if a["id"] == "cx-pro":
                a["week"] = 80
                a["extra_usage"] = False
        q = snapshot()
        q["codex"] = {"accounts": accts, "active": "system", "state": "有效"}
        chain, blocked = router.chain(role="default", size="small", q=q, now=now)
        codex = [c for c in chain if c["pool"] == "codex"]
        # only gpt-6.3-astra is routed; the free system account does not offer it
        self.assertTrue(codex)
        self.assertEqual({c["model"] for c in codex}, {"gpt-6.3-astra"})
        self.assertEqual({c["account"] for c in codex}, {"cx-pro"})
        # the free system account is skipped (its models cache has no gpt-6.3-astra)
        self.assertNotIn("system", {c["account"] for c in codex})
        # when the Pro account has no quota either, the reason names the missing model
        for a in accts:
            if a["id"] == "cx-pro":
                a["week"] = 0
        chain, blocked = router.chain(role="default", size="small", q=q, now=now)
        self.assertNotIn("codex", [c["pool"] for c in chain])
        self.assertIn("账号未提供 gpt-6.3-astra", blocked["codex"])

    def test_account_rows_two_codex_accounts_and_month_window(self):
        data = sources.account_rows(account_payload())
        cx = {a["id"]: a for a in data["codex"]["accounts"]}
        self.assertEqual(set(cx), {"system", "cx-pro"})
        self.assertTrue(cx["system"]["active"])
        self.assertEqual(cx["system"]["window"], "month")
        self.assertEqual(cx["system"]["week"], 26)
        self.assertEqual(cx["system"]["plan"], "free")
        self.assertFalse(cx["cx-pro"]["active"])
        self.assertEqual(cx["cx-pro"]["window"], "week")
        self.assertEqual(cx["cx-pro"]["week"], 0)
        self.assertTrue(cx["cx-pro"]["extra_usage"])
        self.assertEqual(data["codex"]["active"], "system")

    def test_account_rows_antigravity_per_account(self):
        import time as _t

        now = int(_t.time())
        data = sources.account_rows(account_payload(now=now))
        rows = {a["id"]: a for a in data["agy"]["accounts"]}
        self.assertEqual(len(rows), 3)
        self.assertTrue(rows["agy-b"]["active"])
        self.assertEqual(rows["agy-b"]["week"], 0)        # gemini weekly remaining
        self.assertNotIn("short", rows["agy-b"])         # gemini-5h disabled on this account
        self.assertEqual(sources.status(rows["agy-b"], now), "有效")
        # inactive accounts whose reading is old are stale, not usable as-is
        self.assertEqual(sources.status(rows["agy-a"], now), "未激活（旧读数）")
        third = {a["id"]: a for a in data["third"]["accounts"]}
        self.assertEqual(third["agy-a"]["week"], 96)
        self.assertEqual(third["agy-b"]["week"], 4)
        self.assertEqual(third["agy-b"]["short"], 9)

    def test_route_codex_uses_active_account_then_switches(self):
        import time as _t

        now = int(_t.time())
        data = sources.account_rows(account_payload(now=now))
        q = snapshot()
        q["codex"] = {**data["codex"]["accounts"][0], "accounts": data["codex"]["accounts"], "active": "system", "state": "有效"}
        q["codex"]["accounts"] = [{**a, "state": sources.status(a, now)} for a in data["codex"]["accounts"]]
        chain, _ = router.chain(role="default", size="small", q=q, now=now)
        self.assertEqual(chain[0]["pool"], "codex")
        self.assertEqual(chain[0]["account"], "system")
        self.assertTrue(chain[0]["account_active"])
        self.assertFalse(chain[0]["needs_switch"])

        # system exhausted, managed Pro fresh with quota -> switch
        data["codex"]["accounts"][0].update({"week": 0})
        data["codex"]["accounts"][1].update({"week": 80, "extra_usage": False})
        q["codex"]["accounts"] = [{**a, "state": sources.status(a, now)} for a in data["codex"]["accounts"]]
        q["codex"]["state"] = "有效"
        chain, _ = router.chain(role="default", size="small", q=q, now=now)
        codex = [c for c in chain if c["pool"] == "codex"]
        self.assertTrue(codex)
        self.assertEqual(codex[0]["account"], "cx-pro")
        self.assertTrue(codex[0]["needs_switch"])
        self.assertEqual(codex[0]["account_active"], False)

    def test_route_stale_antigravity_account_is_switchable_candidate(self):
        import time as _t

        now = int(_t.time())
        data = sources.account_rows(account_payload(now=now))
        q = snapshot(codex=row(0))
        for key in ("agy", "third"):
            accts = [{**a, "state": sources.status(a, now)} for a in data[key]["accounts"]]
            q[key] = {"accounts": accts, "active": data[key]["active"], "state": "有效"}
        chain, _ = router.chain(role="bot", size="medium", q=q, now=now)
        third = [c for c in chain if c["pool"] == "third"]
        # active bshkxa 3p weekly 4% remaining qualifies for bots
        self.assertTrue(third)
        self.assertEqual(third[0]["account"], "agy-b")
        self.assertFalse(third[0]["needs_switch"])
        # qq account's old 3p reading (96% remaining) is a switchable fallback
        self.assertTrue(any(c["account"] == "agy-a" and c["needs_switch"] and c["stale"] for c in third))
        # gemini pool: active is 0%; qq's old reading has 1% left -> switchable candidate
        # (no 20% floor, no 1% bot threshold); agy-h is at 0% and skipped
        agy = [c for c in chain if c["pool"] == "agy"]
        self.assertEqual(list(dict.fromkeys(c["account"] for c in agy)), ["agy-a"])
        self.assertTrue(agy[0]["needs_switch"] and agy[0]["stale"])

    def test_extra_usage_account_never_uses_paid_overflow(self):
        for role in ("default", "bot", "review"):
            # included quota covers the estimate (no 20% floor needed) -> usable
            for week in (80, 15, 5):
                q = snapshot(codex={**row(week), "extra_usage": True})
                chain, _ = router.chain(role=role, size="small", q=q)
                self.assertIn("codex", [c["pool"] for c in chain], (role, week))
            # remaining included quota no longer covers the estimate -> skipped, never paid
            q = snapshot(codex={**row(0.5), "extra_usage": True})
            chain, blocked = router.chain(role=role, size="small", q=q)
            self.assertNotIn("codex", [c["pool"] for c in chain], role)
            self.assertIn("extraUsage", blocked["codex"])
        # accounts without paid overflow may use any remaining quota
        for role in ("default", "bot", "review"):
            chain, _ = router.chain(role=role, size="small", q=snapshot(codex=row(0.5)))
            self.assertIn("codex", [c["pool"] for c in chain], role)
        # a large estimate needs more headroom on a paid-overflow account
        chain, blocked = router.chain(role="default", size="large", q=snapshot(codex={**row(9), "extra_usage": True}))
        self.assertNotIn("codex", [c["pool"] for c in chain])
        self.assertIn("extraUsage", blocked["codex"])

    def test_switch_account_warning(self):
        import time as _t

        now = int(_t.time())
        data = sources.account_rows(account_payload(now=now))
        q = snapshot()
        accts = [{**a, "state": sources.status(a, now)} for a in data["codex"]["accounts"]]
        accts[0]["week"] = 0
        accts[1].update({"week": 80, "extra_usage": False})
        q["codex"] = {**accts[1], "accounts": accts, "active": "system"}
        chain, _ = router.chain(role="default", size="small", q=q, now=now)
        codex = [c for c in chain if c["pool"] == "codex"][0]
        self.assertTrue(any("切换账号" in w for w in codex["warnings"]))
        self.assertFalse(any("extraUsage" in w for w in codex["warnings"]))

    def test_guard_switches_account_before_bot_set(self):
        import tempfile
        import time as _t
        from unittest import mock

        import guard

        now = int(_t.time())
        data = sources.account_rows(account_payload(now=now))
        q = snapshot(codex=row(0), agy=row(0), third=row(0))
        accts = [{**a, "state": sources.status(a, now)} for a in data["codex"]["accounts"]]
        accts[0]["week"] = 0
        accts[1].update({"week": 80, "extra_usage": False})
        q["codex"] = {**accts[1], "accounts": accts, "active": "system"}
        notice = {
            "id": "msg_notice3", "type": "status", "subject": "Re: 干活",
            "body": "质量与独立验收's turn failed: Codex couldn't use gpt-6-luna. Pick another model and send again. It ended without answering your handoff.",
            "created_at": _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(now + 5)),
        }
        full = {**notice, "payload": '{"aboutRequest":"msg_orig3"}', "thread_id": "msg_orig3"}
        orig = {"id": "msg_orig3", "type": "handoff", "subject": "干活", "body": "请处理"}
        calls = []

        def fake_orca(*args):
            calls.append(tuple(args))
            if args[:2] == ("orchestration", "inbox"):
                if "--id" in args:
                    mid = args[args.index("--id") + 1]
                    return {"result": {"messages": [full if mid == "msg_notice3" else orig]}}
            return {"result": {}}

        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(guard, "ROOT", Path(d)), \
             mock.patch.object(guard, "orca", fake_orca), \
             mock.patch.object(guard, "inbox", lambda limit=200: [notice]), \
             mock.patch.object(guard, "bots", lambda: {"质量与独立验收": {"name": "质量与独立验收", "agent": "codex"}}), \
             mock.patch.object(guard.store, "states", lambda root=None: q):
            rc = guard.main(["--apply", "--quiet"])
            self.assertEqual(rc, 0)
            state = json.loads((Path(d) / "guard-state.json").read_text())
        seq = [c[:2] for c in calls if c[:2] in (("account", "select"), ("bot", "set"), ("orchestration", "send"))]
        self.assertEqual(seq[0], ("account", "select"))
        self.assertIn(("bot", "set"), seq)
        sel = [c for c in calls if c[:2] == ("account", "select")][0]
        self.assertEqual(sel[sel.index("--agent") + 1], "codex")
        self.assertEqual(sel[sel.index("--account") + 1], "cx-pro")
        self.assertEqual(state["handled"]["msg_notice3"]["account"], "cx-pro")

    def test_main_quota_prints_per_account_lines(self):
        import io
        import tempfile
        import time as _t
        from contextlib import redirect_stdout
        from unittest import mock

        import main as m

        now = int(_t.time())
        data = sources.account_rows(account_payload(now=now))
        q = snapshot()
        for key in ("codex", "agy", "third"):
            accts = [{**a, "state": sources.status(a, now)} for a in data[key]["accounts"]]
            summary = {**accts[0], "accounts": accts, "active": data[key]["active"]}
            summary["state"] = sources.status(summary, now)
            q[key] = summary
        with tempfile.TemporaryDirectory() as d, mock.patch.object(m, "ROOT", Path(d)), \
             mock.patch.object(m.store, "states", lambda root=None: q):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = m.main(["quota", "--cached"])
        self.assertEqual(rc, 0)
        text = buf.getvalue()
        self.assertIn("月余 26.00%", text)
        self.assertIn("Personal (Pro)", text)
        self.assertIn("extraUsage 已开启", text)
        self.assertIn("bshkxa@gmail.com", text)
        self.assertIn("未激活", text)


if __name__ == "__main__":
    unittest.main()
