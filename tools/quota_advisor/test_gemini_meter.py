"""Synthetic local Gemini receipts, quota windows and observer isolation."""

import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cost_meter as cm
import display
import gemini_capture as cap
import gemini_meter as gm
import main
import receipts as rc

A, B = cap.MODELS
G = A + "/high"


def row(i, **kw):
    return {
        "task": rc.digest(str(i)),
        "round": 1,
        "actor": "agy",
        "model": A,
        "effort": "high",
        "pool": "agy",
        "result": "pass",
        "kind": "build",
        "size": "medium",
        "start": 100,
        "end": 200,
        "active_seconds": 100,
        "state": "done",
        **kw,
    }


def q(t, week=1000, short=900, left=98):
    return {
        "at": t,
        "week": left,
        "short": left - 5,
        "reset": week,
        "short_reset": short,
        "ttl": 120,
    }


def call(d, s="session-A", m=A + "-high", **kw):
    return {
        "hookEventName": "PostInvocation",
        "modelName": m,
        "conversationId": s,
        "workspacePaths": [str(d)],
        "initialNumSteps": 12,
        "invocationNum": 2,
        "lastUserInput": "PRIVATE",
        **kw,
    }


def status(d, i=0, o=0, s="session-A", m=A, e="high"):
    return {
        "cwd": str(d),
        "conversation_id": s,
        "model": {"id": m, "effort": e},
        "context_window": {"total_input_tokens": i, "total_output_tokens": o},
        "conversation_title": "PRIVATE",
    }


class Probe(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.profile = {
            "models": {
                m: {"client": "agy", "pools": ["agy"], "efforts": cap.LEVELS}
                for m in cap.MODELS
            }
        }
        main.write(self.root / "routing.json", self.profile)
        self.a = self.root / "a"
        self.b = self.root / "b"
        self.idx = {
            "actor": "agy",
            "threads": [],
            "at": 100,
            "tree": rc.digest(str(self.a)),
        }
        self.uid = row(1)["task"]
        self.index = {self.uid: self.idx}
        self.persist()

    def persist(self):
        main.write(self.root / "receipt-index.json", self.index)

    def emit(self, event, t=112):
        rc.receive(self.root, "agy", event, t)

    def events(self, uid=None):
        return rc.events(self.root, uid or self.uid, 0, 10**12)

    def test_all_six_and_dedupe(self):
        for m in cap.MODELS:
            for level in cap.LEVELS:
                item = rc.normalize(
                    "agy", call(self.a, m=m + "-" + level), self.profile["models"]
                )[1]
                self.assertEqual(gm.group(item), m + "/" + level)
                self.assertNotIn("PRIVATE", str(item))
                self.assertNotIn("session-A", str(item))
                self.assertEqual(
                    gm.summarize([item, item])["levels"][m + "/" + level]["calls"], 1
                )
        self.assertEqual(cap.level("gemini-4-helium-high", None), (B, "high"))
        self.assertEqual(cap.level(A + "-low", "high"), (None, None))
        self.assertNotIn("model", cap.status(status(self.a, e="low"))[1])

    def test_native_status_labels_and_start(self):
        for label, model in (("Neon", A), ("Helium", B)):
            for suffix in ("High", "Medium", "XHigh"):
                e = suffix.lower()
                name = f"Gemini {label} ({suffix})"
                parsed = cap.status(status(self.a, 125, 25, m=name, e=e))[1]
                self.assertEqual(gm.group(parsed), model + "/" + e)
                item = rc.normalize(
                    "agy",
                    call(self.a, m=name, initialNumSteps=0, invocationNum=0),
                    self.profile["models"],
                )[1]
                out = gm.summarize([parsed, item])
                self.assertEqual(out["levels"][model + "/" + e]["tokens"], 150)
                self.assertFalse(out["flags"])
        self.assertIsNone(cap.status(status(self.a, s="")))
        self.assertNotIn(
            "model", cap.status(status(self.a, m="Gemini Neon (Medium)", e="high"))[1]
        )

    def test_two_tasks_counters(self):
        self.index[row(2)["task"]] = {**self.idx, "tree": rc.digest(str(self.b))}
        self.persist()
        for d, s, m in [(self.a, "a", A), (self.b, "b", B)]:
            cap.observe(self.root, status(d, s=s, m=m), 101)
            self.emit(call(d, s, m + "-high"))
            self.emit(call(d, s, m + "-high"))
            for _ in range(2):
                cap.observe(self.root, status(d, 110, 10, s, m), 119)
        state = {"since": 80}
        rows = [row(1, overlap=True), row(2, overlap=True, model=B)]
        gm.collect(self.root, state, rows, 240)
        first = copy.deepcopy(state)
        gm.collect(self.root, state, rows, 245)
        self.assertEqual(state, first)
        _, detail, summary = gm.compare(state, rows)
        for k in (G, B + "/high"):
            self.assertEqual(summary["levels"][k]["tokens"], 120)
            self.assertEqual(summary["levels"][k]["calls"], 1)
        self.assertEqual(summary["partial"], 0)
        self.assertTrue(
            all(x["usage"]["week"] == (None, None) for x in detail.values())
        )
        self.assertNotIn(str(self.root), str(state))

    def test_root_and_ambiguity(self):
        self.index[row(2)["task"]] = self.idx.copy()
        self.idx["threads"] = [rc.digest("root")]
        self.persist()
        self.emit(call(self.a))
        self.assertEqual(len(self.events(cap.SHARED)), 1)
        self.assertFalse(self.events())
        self.emit(call(self.a, s="child", rootConversationId="root"))
        self.assertEqual(len(self.events()), 1)
        state = {"since": 100}
        gm.collect(self.root, state, [row(1), row(2)], 222)
        self.assertIn("child", state["tasks"][cm.key(row(1))]["flags"])
        self.assertIn("ambiguous", state["tasks"][cm.key(row(2))]["flags"])
        self.assertEqual(state["shared"]["levels"][G]["calls"], 1)

    def test_lifecycle_forecast_feedback_isolated(self):
        desk = self.root / "desk"
        path = desk / "tasks/demo/job"
        path.mkdir(parents=True)
        main.write(self.root / "settings.json", {"desk": str(desk)})
        history = []
        rows = []
        gm.refresh(self.root, [], {"agy": q(80)}, 80, main.write)
        for t, state in [(100, "active"), (200, "review")]:
            task = {
                "project": "demo",
                "id": "job",
                "agent": "agy",
                "next": "实现功能",
                "updated": datetime.fromtimestamp(t, UTC).isoformat(),
                "state": state,
                "tree": str(self.a),
            }
            history.append(json.dumps(task))
            main.write(path / "task.json", task)
            main.write(path / "history.jsonl", "\n".join(history))
            quota = {"agy": q(t, left=98 if state == "active" else 94)}
            main.track(desk, rows, quota, t, self.root, self.profile)
            main.write(self.root / "outcomes.json", rows)
            _, _, m = gm.refresh(self.root, rows, quota, t, main.write)
            if state == "active":
                self.assertEqual(m["frozen"], 1)
                cap.observe(self.root, status(self.a), 101)
                self.emit(call(self.a))
                cap.observe(self.root, status(self.a, 110, 10), 119)
        args = main.parser().parse_args(
            ["feedback", "demo", "job", "--round", "1", "--json"]
        )
        out = main.run(args, self.root)
        self.assertEqual(out["gemini_cost"]["levels"][G]["tokens"], 120)
        self.assertEqual(out["gemini_cost"]["prediction"]["short"]["baseline_pp"], 8)
        self.assertEqual(out["gemini_cost"]["usage"]["short"], ("window", 4))
        self.assertNotIn("week_pp", rows[0])
        self.assertNotIn("gemini_cost", rows[0])
        self.assertEqual(out["result"], "pending")
        self.assertIn("120 tokens", main.outcomes.text(out))

    def test_boundaries(self):
        self.emit(call(self.b))
        self.emit(call(self.a), 400)
        (self.root / "paused").touch()
        self.emit(call(self.a))
        cap.observe(self.root, status(self.a), 112)
        gm.refresh(self.root, [], {}, 112, main.write)
        self.assertFalse((self.root / gm.FILE).exists())
        self.assertFalse(self.events())

    def test_hook_replaces_status(self):
        cap.observe(self.root, status(self.a), 105)
        self.emit(
            call(
                self.a,
                usage={
                    "input_tokens": 100,
                    "cache_read_tokens": 60,
                    "output_tokens": 20,
                    "thinking_tokens": 11,
                    "total_tokens": 120,
                },
            )
        )
        cap.observe(self.root, status(self.a, 100, 20), 120)
        v = gm.summarize(self.events())["levels"][G]
        self.assertEqual((v["tokens"], v["cached"], v["thinking"]), (120, 60, 11))
        self.assertNotIn("status_deltas", v)

    def test_missing_and_transition(self):
        cap.observe(self.root, status(self.a, 140, 20), 105)
        self.emit(call(self.a))
        v = gm.summarize(self.events())
        self.assertIn("late_start", v["flags"])
        self.assertNotIn("tokens", v["levels"][G])
        cap.observe(self.root, status(self.a, 160, 22, m=B), 120)
        cap.observe(self.root, status(self.a, 100, 18, m=B), 130)
        v = gm.summarize(self.events())
        self.assertEqual(v["levels"]["unknown"]["tokens"], 22)
        self.assertIn("counter_reset", v["flags"])

    def test_real_entrypoints_synthetic_io(self):
        # Exercise actual isolated Python commands with a private copy of the adapter.
        for f in ("gemini_capture.py", "receipts.py", "sources.py"):
            shutil.copy2(Path(__file__).with_name(f), self.root / f)
        self.idx["at"] = int(time.time())
        self.persist()
        for cmd, data in [
            (["gemini_capture.py"], status(self.a)),
            (["receipts.py", "agy"], call(self.a)),
            (["gemini_capture.py"], status(self.a, 1000, 25)),
        ]:
            p = subprocess.run(
                [sys.executable, "-I", "-B", *cmd],
                input=json.dumps(data),
                cwd=self.root,
                text=True,
                capture_output=True,
                timeout=3,
                check=True,
            )
            self.assertFalse(p.stdout + p.stderr)
        events = self.events()
        self.assertEqual(gm.summarize(events)["levels"][G]["tokens"], 1025)
        self.assertNotIn("PRIVATE", str(events))
        self.assertNotIn("session-A", str(events))
        self.assertEqual(
            os.stat(self.root / "receipts" / (self.uid + ".jsonl")).st_mode & 0o777,
            0o600,
        )


class Comparison(unittest.TestCase):
    def test_windows(self):
        state = {}
        gm.advance(state, q(0, 10, 5), 0)
        gm.advance(state, q(5, 10, 18005), 5)
        self.assertEqual(state["short"]["reset"], 18005)
        self.assertFalse(state.get("completed"))
        for t in range(10, 10 + 2 * cm.WEEK + 1, 1800):
            r = 10 + ((t - 10) // cm.WEEK + 1) * cm.WEEK
            s = 5 + ((t - 5) // 18000 + 1) * 18000
            gm.advance(state, q(t, r, s), t)
        self.assertEqual(state["completed"], 2)
        self.assertEqual(
            [x["complete"] for x in state["past_week"]], [False, True, True]
        )
        self.assertGreater(len(state["past_short"]), 60)
        self.assertNotIn("promote", state)
        self.assertIn(
            "待复核", display.gemini_text({"gemini_meter": gm.compare(state, [])[2]})
        )
        state.update(at=t, since=0)
        gm.compare(state, [row(5, start=t, end=None)], True)
        self.assertFalse(state["forecasts"])

    def test_bad_window(self):
        state = {}
        gm.advance(state, q(1, 10), 1)
        gm.advance(state, q(10, 10 + cm.WEEK), 10)
        gm.advance(state, q(20, 10 + cm.WEEK, left=99), 20)
        self.assertEqual(state["week"]["rebounds"], 1)
        gm.advance(state, q(5000, 10 + cm.WEEK, 7000), 5000)
        self.assertFalse(state["week"]["full"])
        gm.advance(state, q(5010, 10 + cm.WEEK, 7000), 5500)
        self.assertEqual(state["week"]["at"], 5000)

    def test_frozen_dual_estimates_and_overlap(self):
        rows = [
            row(i, week_pp=1, short_pp=3, usage_source="reported") for i in range(3)
        ]
        new = row(4, start=300, end=None, result="pending", state="active")
        item = {"levels": {G: {"tokens": 100}}, "flags": []}
        state = {"since": 1, "at": 301, "tasks": {cm.key(r): item for r in rows}}
        gm.advance(state, q(301), 301)
        l, d, m = gm.compare(state, rows + [new], True)
        pred = d[cm.key(new)]["prediction"]
        self.assertNotEqual(pred["week"]["shadow_pp"], pred["short"]["shadow_pp"])
        self.assertIsNone(
            l.predict(B + "/high", "build", "medium", [])["week"]["shadow_pp"]
        )
        self.assertIsNone(
            l.predict(A + "/medium", "build", "medium", [])["short"]["shadow_pp"]
        )
        self.assertEqual(m["active_reserve"]["known"], 1)
        state["tasks"][cm.key(new)] = {"levels": {G: {"tokens": 150}}, "flags": []}
        new.update(result="pass", state="done", end=420, overlap=True)
        _, d, m = gm.compare(state, rows + [new], True)
        self.assertEqual(d[cm.key(new)]["prediction"], pred)
        self.assertEqual(d[cm.key(new)]["estimates"], {"week": 1.5, "short": 4.5})
        self.assertEqual(m["errors"]["week"]["verified"]["n"], 0)
        new.update(week_pp=2, short_pp=4, usage_source="reported")
        _, d, m = gm.compare(state, rows + [new], True)
        self.assertEqual(m["by_cycle"]["1000"]["week"]["verified"]["n"], 1)
        self.assertEqual(m["by_effort"][G]["short"]["verified"]["n"], 1)
        new.update(end=901)
        _, d, m = gm.compare(state, rows + [new], True)
        self.assertEqual(m["errors"]["short"]["verified"]["n"], 0)
        self.assertEqual(m["errors"]["week"]["verified"]["n"], 1)
        new.update(size="large")
        self.assertEqual(
            gm.compare(state, rows + [new], True)[2]["errors"]["week"]["verified"]["n"],
            0,
        )

    def test_sparse_and_window_proxy(self):
        rows = [
            row(
                i,
                meter_closed=True,
                opening={"at": 100, "week": 80, "short": 50},
                latest={"at": 201, "week": 79, "short": 48},
            )
            for i in range(3)
        ]
        state = {
            "tasks": {
                cm.key(r): {"levels": {G: {"calls": 1}}, "flags": ["no_totals"]}
                for r in rows
            }
        }
        for n in (2, 3):
            l, _, _ = gm.compare(state, rows[:n])
            v = l.predict(G, "build", "medium", [])
            self.assertEqual(v["week"]["shadow_pp"] is None, n < 3)
            self.assertEqual(v["short"]["source"], "window")
            self.assertIsNone(v["short"]["pp_per_token"])
        preview = {
            "snapshot": {"task": {"kind": "build", "size": "medium", "tags": []}},
            "plans": [
                {
                    "parts": [
                        {
                            "model": A,
                            "effort": "high",
                            "scope": "full",
                            "pool": "agy",
                            "week_estimate_pp": 4,
                            "short_estimate_pp": 8,
                        }
                    ]
                }
            ],
        }
        old = copy.deepcopy(preview)
        self.assertEqual(gm.preview(l, preview)[G], v)
        self.assertEqual(old, preview)

    def test_archived_swarm_isolated(self):
        rows = [
            row(
                i,
                focus="swarm",
                reworks=0,
                overlap=True,
                seconds=100,
                active_seconds=100,
                tokens_observed=150,
            )
            for i in range(4)
        ]
        rows[-1]["result"] = "pending"
        profile = {
            "tasks": {
                cm.key(r): {
                    "archive": "swarm",
                    "execution": "success",
                    "levels": {G: {"tokens": 150}},
                    "children": {G: {"tokens": 450}},
                    "sessions": 4,
                    "flags": [],
                }
                for r in rows
            }
        }
        profile["tasks"]["error.1"] = {
            **profile["tasks"][cm.key(rows[0])],
            "execution": "error",
        }
        learning, _, m = gm.compare(profile, rows)
        h = m["swarm_history"]
        self.assertEqual((h["completed"], h["accepted"], h["children"]), (4, 3, 15))
        self.assertEqual((h["parent_tokens"], h["child_tokens"]), (750, 2250))
        self.assertIn("历史协作任务", display.gemini_table({"gemini_meter": m}))
        normal = learning.predict(G, "build", "medium", [])
        self.assertEqual(normal["short"]["work_samples"], 0)
        self.assertNotIn("observed_workload", normal["week"])
        tags = main.hybrid.task_features(
            {"kind": "build", "size": "medium", "priority": "normal", "current": "agy"},
            "/swarm",
            "swarm",
        )
        self.assertEqual(tags["axes"], main.hybrid.DEFAULTS["build"])
        for name, p in learning.predict(G, "build", "medium", tags["tags"]).items():
            self.assertEqual(p["work_samples"], 3)
            self.assertIsNone(p["shadow_pp"])
            self.assertEqual(p["observed_workload"]["n"], 4)
            self.assertEqual(m["errors"][name]["verified"]["n"], 0)
        self.assertNotIn(G + "/agy", main.outcomes.stats(rows, "build", "medium", []))
        self.assertEqual(
            main.outcomes.stats(rows, "build", "medium", ["swarm"])[G + "/agy"]["n"], 3
        )

    def test_external_repair_and_rejected_original(self):
        rows = [
            row(1, reworks=0, seconds=100),
            row(2, reworks=1, external_reworks=1, seconds=200),
            row(3, result="fail", first_attempt_failed=True),
            row(4, result="pending"),
        ]
        for r in rows:
            r.update(focus="swarm", tokens_observed=150)
            r.setdefault("seconds", 100)
        profile = {
            "tasks": {
                cm.key(r): {
                    "archive": "swarm",
                    "execution": "success",
                    "levels": {G: {"tokens": 150}},
                    "children": {},
                    "sessions": 1,
                    "flags": [],
                }
                for r in rows
            }
        }
        learning, _, m = gm.compare(profile, rows)
        h = m["swarm_history"]
        self.assertEqual((h["accepted"], h["failed"], h["pending"]), (2, 1, 1))
        self.assertEqual((h["external_reworks"], h["first_pass"]), (1, 1))
        self.assertIn("外部修正 1 次", display.gemini_table({"gemini_meter": m}))
        info = main.outcomes.stats(rows, "build", "medium", ["swarm"])[G + "/agy"]
        self.assertEqual(
            (info["attempts_known"], info["first_pass"], info["reworks_n"]), (3, 1, 2)
        )
        self.assertEqual((info["seconds"], info["tokens_observed_n"]), (100, 1))
        self.assertEqual(
            learning.predict(G, "build", "medium", ["swarm"])["week"]["work_samples"], 1
        )
        failed = [row(i, result="fail", first_attempt_failed=True) for i in range(3)]
        negative = main.outcomes.stats(failed, "build", "medium", [])[G + "/agy"]
        self.assertNotIn("reworks", negative)
        self.assertLess(main.outcomes.adjustment(negative, {}), 0)

    def test_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            with patch.object(main, "write", side_effect=AssertionError):
                _, _, m = gm.refresh(root, [], {}, 300, None)
            self.assertIn("Gemini 分档计量", display.gemini_table({"gemini_meter": m}))
            self.assertEqual(m["tasks"], 0)
