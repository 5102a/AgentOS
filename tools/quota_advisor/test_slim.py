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

class GuardWorkerTests(unittest.TestCase):
    def _run(self, messages, show_state, bots_map, fake_extra=None):
        import tempfile
        import time as _t
        from unittest import mock

        import guard

        calls = []

        def fake_orca(*args):
            calls.append(tuple(args))
            if args[:2] == ("orchestration", "worker-show"):
                return {"result": show_state}
            if args[:2] == ("orchestration", "worker-start"):
                return {"result": {"dispatchId": "ctx_new1"}}
            if args[:2] == ("orchestration", "send"):
                return {"result": {"messageId": "msg_sent1"}}
            if args[:2] == ("bot", "set"):
                return {"result": {}}
            if args[:2] == ("orchestration", "inbox"):
                if "--id" in args:
                    return {"result": {"messages": [fake_extra.get(args[args.index("--id") + 1])] if fake_extra else []}}
            if args[:2] == ("bot", "list"):
                return {"result": {"bots": bots_map}}
            return {"result": {}}

        d = tempfile.mkdtemp()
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
        self.assertEqual(a[a.index("--model") + 1], "gpt-6-luna")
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
        # agy is at 4% but role=bot may use its reserved segment; a different harness (codex) comes first
        chosen_agent = sets[0][sets[0].index("--agent") + 1]
        self.assertNotEqual(chosen_agent, "antigravity")
        self.assertEqual(state["handled"]["msg_notice2"]["kind"], "bot")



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


if __name__ == "__main__":
    unittest.main()
