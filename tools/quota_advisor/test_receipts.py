"""No client calls, account data, live repositories or installed hooks."""

import json
import os
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import display
import main
import outcomes
import receipts as rc


class Capture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.uid = rc.task_key("demo", "sample")
        self.task = {
            "project": "demo",
            "id": "sample",
            "tree": str(self.root / "workspace"),
        }
        self.r = {
            "actor": "codex",
            "task": self.uid,
            "state": "active",
            "start": 100,
            "end": None,
            "result": "pending",
        }
        self.profile = {
            "models": {
                "alpha": {"client": "codex", "efforts": ["high"], "pools": ["codex"]},
                "beta": {"client": "agy", "efforts": ["high"], "pools": ["agy"]},
            }
        }
        self.data = {
            "hook_event_name": "PostModelRequest",
            "session_id": "sid",
            "model": "alpha",
            "reasoning_effort": "high",
            "status": "completed",
            "token_usage": {"total_tokens": 42},
            "cwd": self.task["tree"],
            "request_id": "unique",
            "prompt": "sensitive",
            "error": "sensitive",
        }
        main.write(self.root / "routing.json", self.profile)
        main.write(
            self.root / "receipt-index.json",
            rc.enrich(self.root, [(self.r, self.task)], self.profile, 100, self.root),
        )

    def refresh(self):
        return rc.enrich(self.root, [(self.r, self.task)], self.profile, 125, self.root)

    def test_hook_privacy(self):
        for _ in range(2):
            rc.receive(self.root, "codex", self.data, 126)
        path = self.root / "receipts" / (self.uid + ".jsonl")
        for s in ("unique", "sensitive", "sid", str(self.root)):
            self.assertNotIn(s, path.read_text())
        rc.enrich(self.root, [(self.r, self.task)], self.profile, 130, self.root)
        self.assertEqual(self.r["tokens_observed"], 42)
        self.assertEqual(self.r["model"], "alpha")
        self.assertFalse(self.r["end"])
        self.assertEqual(path.stat().st_mode & 0o077, 0)

    def test_same_session_different_folder(self):
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "sid"}):
            rc.marker(self.root, "demo", "sample", "codex", None, True, 100)
        main.write(
            self.root / "receipt-index.json",
            rc.enrich(self.root, [(self.r, self.task)], self.profile, 100, self.root),
        )
        rc.receive(self.root, "codex", {**self.data, "cwd": str(self.root)}, 125)
        self.refresh()
        self.assertEqual(self.r["effort"], "high")

    def test_ignored(self):
        rc.receive(self.root, "codex", {**self.data, "cwd": str(self.root)}, 126)
        rc.receive(self.root, "codex", self.data, 410)
        (self.root / "paused").touch()
        rc.receive(self.root, "codex", self.data, 126)
        self.assertFalse((self.root / "receipts").exists())

    def test_ambiguous(self):
        index = self.refresh()
        index["a" * 64] = index[self.uid]
        main.write(self.root / "receipt-index.json", index)
        rc.receive(self.root, "codex", self.data, 126)
        self.assertFalse((self.root / "receipts").exists())

    def test_unsupported(self):
        rc.receive(self.root, "codex", {**self.data, "reasoning_effort": "low"}, 125)
        self.refresh()
        self.assertNotIn("model", self.r)

    def test_failure_not_acceptance(self):
        rc.receive(self.root, "codex", {**self.data, "status": "failed"}, 125)
        self.refresh()
        self.assertEqual(self.r["result"], "pending")
        self.assertEqual(self.r["tokens_observed"], 42)
        self.assertNotIn("model", self.r)

    def test_mixed(self):
        rc.receive(self.root, "codex", self.data, 125)
        self.refresh()
        rc.receive(
            self.root,
            "codex",
            {**self.data, "model": "unknown-model", "request_id": "other"},
            125,
        )
        self.refresh()
        self.assertNotIn("model", self.r)
        self.assertEqual(self.r["tokens_observed"], 84)

    def test_agy(self):
        self.r["actor"] = "agy"
        main.write(
            self.root / "receipt-index.json",
            rc.enrich(self.root, [(self.r, self.task)], self.profile, 100, self.root),
        )
        rc.receive(
            self.root,
            "agy",
            {
                "modelName": "beta-high",
                "workspacePaths": [self.task["tree"]],
                "hookEventName": "PostInvocation",
                "conversationId": "other",
            },
            125,
        )
        self.refresh()
        self.assertEqual(self.r["model"], "beta")
        self.assertNotIn("tokens_observed", self.r)

    def test_omp(self):
        self.profile["models"]["asset"] = {
            "client": "omp",
            "efforts": [],
            "pools": ["go02", "omp"],
        }
        item = rc.normalize(
            "omp",
            {
                "event": "message_end",
                "model": "asset",
                "effort": "high",
                "usage": {"totalTokens": 90},
            },
            self.profile["models"],
        )[1]
        self.r["actor"] = "omp"
        rc.bind(self.r, [item], [], self.profile)
        self.assertEqual(self.r["candidate_model"], "asset")
        self.assertNotIn("pool", self.r)

    def test_metadata(self):
        path = self.root / "synthetic"
        events = []

        def add(ts, k, p):
            events.append(
                json.dumps(
                    {
                        "timestamp": datetime.fromtimestamp(ts, UTC).isoformat(),
                        "ordinal": len(events),
                        "type": k,
                        "payload": p,
                    },
                    separators=(",", ":"),
                )
            )

        def token(ts, n):
            add(
                ts,
                "event_msg",
                {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {"total_tokens": n},
                        "last_token_usage": {"total_tokens": 40},
                    },
                },
            )

        add(97, "turn_context", {"model": "alpha", "effort": "high"})
        token(98, 140)
        add(110, "response_item", {"type": "other"})
        token(111, 180)
        token(112, 180)
        token(141, 220)
        path.write_text("\n".join(events) + "\n")
        data = rc.codex_usage(path, 100, 125)
        self.assertEqual(len(data), 1)
        rc.bind(self.r, [], data, self.profile)
        self.assertEqual(self.r["tokens_observed"], 40)
        rc.bind(
            self.r,
            [rc.normalize("codex", self.data, self.profile["models"])[1]],
            data,
            self.profile,
        )
        self.assertEqual(self.r["tokens_observed"], 42)

    def test_verdict(self):
        with patch.dict(os.environ, {}, clear=True):
            rc.marker(self.root, "demo", "sample", "codex", None, True, 100)
            rc.marker(self.root, "demo", "sample", "codex", "测试全部通过", False, 105)
            self.refresh()
            self.assertEqual(self.r["result"], "pending")
            rc.marker(self.root, "demo", "sample", "codex", "退回返工", False, 110)
            self.refresh()
            self.refresh()
            self.assertEqual(self.r["reworks"], 1)
            rc.marker(self.root, "demo", "sample", "codex", "验收通过", False, 120)
            self.refresh()
            self.assertEqual(self.r["result"], "pass")
            self.assertEqual(self.r["reworks"], 1)

    def test_agent_cannot_approve_itself(self):
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "sid"}):
            rc.marker(self.root, "demo", "sample", "codex", "验收通过", False, 110)
            self.refresh()
            self.assertEqual(self.r["result"], "pending")

    def test_manual_priority(self):
        self.r.update(manual_result=True, result="fail")
        rc.adjudicate(
            self.root, self.r, self.task, [{"event": "task", "result": "pass"}]
        )
        self.assertEqual(self.r["result"], "fail")

    def test_suite(self):
        self.r.update(state="review", end=123)
        main.write(self.root / "acceptance.json", {"demo": {"sample": ["check"]}})
        with (
            patch.object(rc, "revision", return_value="a" * 40),
            patch.object(rc.time, "time", return_value=115),
        ):
            self.assertIsNone(
                rc.suite_start(self.root, "demo", "sample", self.root, ["other"])
            )
            ticket = rc.suite_start(self.root, "demo", "sample", self.root, ["check"])
            rc.suite_end(self.root, ticket, self.root, 0)
            with patch.object(rc, "revision", return_value="b" * 40):
                self.refresh()
                self.assertEqual(self.r["result"], "pending")
            self.refresh()
            self.assertEqual(self.r["result"], "pass")

    def test_missing(self):
        self.r.update(
            state="done",
            pool="codex",
            end=124,
            kind="build",
            reworks=0,
            model="alpha",
            effort="high",
        )
        self.assertEqual(rc.missing(self.r), ["验收"])
        self.r["result"] = "pass"
        self.assertEqual(rc.missing(self.r), [])
        self.assertTrue(outcomes.eligible(self.r))
        self.assertFalse(display.attention_table({}))

    def test_reviewer_identity_revision_and_reversal(self):
        rule = {"reviewers": ["reviewer"]}
        event = {
            "id": 1,
            "who": "reviewer",
            "commit": "current",
            "state": "CHANGES_REQUESTED",
            "time": "2026-01-01T00:00:00Z",
        }
        check = lambda items: rc.review_result(rule, "current", items, 1)
        self.assertIsNone(check([{**event, "who": "someone"}]))
        self.assertIsNone(check([{**event, "commit": "old"}]))
        self.assertEqual(check([event]), "rework")
        self.assertIsNone(check([event, {**event, "id": 2, "state": "DISMISSED"}]))
        self.assertEqual(
            check([event, {**event, "id": 2, "state": "APPROVED"}]), "pass"
        )

    def test_pause_and_reselection(self):
        self.r["periods"] = [[100, 109], [123, None]]
        rc.receive(self.root, "codex", self.data, 110)
        self.refresh()
        self.assertNotIn("tokens_observed", self.r)
        rc.receive(self.root, "codex", self.data, 125)
        self.refresh()
        self.assertEqual(self.r["tokens_observed"], 42)

    def test_auto_scored_only_after_actual_acceptance(self):
        desk = self.root / "desk"
        path = desk / "tasks/demo/sample"
        path.mkdir(parents=True)

        def task(epoch, state):
            return {
                **self.task,
                "agent": "codex",
                "next": "实现组件",
                "updated": datetime.fromtimestamp(epoch, UTC).isoformat(),
                "state": state,
            }

        a = task(100, "active")
        b = task(125, "review")
        main.write(path / "history.jsonl", json.dumps(a) + "\n" + json.dumps(b) + "\n")
        main.write(path / "task.json", b)
        rc.receive(self.root, "codex", self.data, 121)
        rows = []
        with patch.dict(os.environ, {}, clear=True):
            rc.marker(self.root, "demo", "sample", "codex", None, True, 100)
            main.track(desk, rows, {}, 125, self.root, self.profile)
            self.assertFalse(outcomes.eligible(rows[0]))
            rc.marker(self.root, "demo", "sample", "codex", "验收通过", False, 126)
            main.track(desk, rows, {}, 126, self.root, self.profile)
            self.assertTrue(outcomes.eligible(rows[0]))
            stats = outcomes.stats(rows, "build", "medium", [])
            self.assertEqual(stats["alpha/high/codex"]["seconds"], 25)
            self.assertEqual(stats["alpha/high/codex"]["tokens_observed"], 42)
            self.assertEqual(stats["alpha/high/codex"]["first_pass"], 1)
            self.assertEqual(outcomes.attention(rows, desk), [])
            rc.marker(self.root, "demo", "sample", "codex", "撤销验收", False, 130)
            main.track(desk, rows, {}, 130, self.root, self.profile)
            self.assertFalse(outcomes.eligible(rows[0]))
