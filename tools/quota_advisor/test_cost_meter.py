"""All fixtures local and synthetic. No live model or usage requests."""

import copy
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cost_meter as cm
import main
import receipts

V = [100, 80, 20, 5, 120]


def counts(n):
    return dict(zip(cm.FIELDS, [i * n for i in V]))


def line(ts, typ="event_msg", **payload):
    obj = {
        "timestamp": datetime.fromtimestamp(ts, UTC).isoformat(),
        "ordinal": 1,
        "type": typ,
        "payload": payload,
    }
    return json.dumps(obj, separators=(",", ":")) + "\n"


def token(ts, n):
    return line(
        ts,
        type="token_count",
        info={"total_token_usage": counts(n), "last_token_usage": counts(1)},
    )


def row(n):
    return {
        "task": str(n),
        "round": 1,
        "actor": "codex",
        "model": cm.MODEL,
        "effort": "high",
        "active_seconds": 19,
        "start": 1,
        "end": 20,
        "result": "pass",
        "kind": "build",
        "size": "medium",
        "pool": "codex",
    }


def quote(t, reset):
    return {"at": t, "ttl": 300, "week": 75, "reset": reset}


class Meter(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.file = self.root / "s.jsonl"
        self.start = line(
            1,
            type="thread_settings_applied",
            thread_settings={"service_tier": "priority"},
        ) + line(1, "turn_context", model=cm.MODEL, effort="high")
        self.stream = {}
        self.state = {"streams": {"a": self.stream}, "since": 0}

    def test_validation(self):
        self.assertEqual(cm.vector(counts(1)), V)
        for k in cm.FIELDS:
            self.assertIsNone(cm.vector({**counts(1), k: -1}))
        self.assertIsNone(cm.vector({**counts(1), "total_tokens": 125}))
        self.assertIsNone(cm.vector({**counts(1), "cached_input_tokens": 101}))
        self.assertEqual(cm.parts(V, "fast")["units"], 0.0496)
        self.assertEqual(cm.parts(V, "standard")["total"], 120)

    def test_overlap_retry_pause_tail(self):
        cmd = line(
            5,
            "response_item",
            type="function_call",
            name="exec",
            arguments="private worktrees/Test/alpha",
        )
        data = (
            self.start
            + token(2, 1)
            + token(3, 1)
            + cmd
            + token(6, 2)
            + token(7, 3)
            + line(8, "turn_context", model=cm.MODEL, effort="persistent")
            + token(11, 4)
            + token(14, 5)
            + token(20, 6)
        )
        links = {
            "a": {**row(1), "periods": [[1, 10], [12, 20]]},
            "b": {**row(2), "start": 4, "end": 8},
        }
        labels = {"a": ("Test", "alpha"), "b": ("Test", "beta")}

        def run():
            cm.scan(self.file, self.stream, links, labels, 30)

        self.file.write_text(data[:-1])
        run()
        with self.file.open("a") as f:
            f.write("\n")
        run()
        old = copy.deepcopy(self.stream)
        run()
        self.assertEqual(old, self.stream)
        self.assertNotIn("private", str(old))
        totals, by, shared, bad, _ = cm.rollup(self.state)
        self.assertEqual(totals["high"]["events"], 3)
        self.assertEqual(by["a"]["high"]["events"], 2)
        self.assertEqual(by["a"]["persistent"]["events"], 1)
        self.assertEqual(shared["high"]["events"], 1)
        self.assertEqual(bad, {"a", "b"})
        self.file.write_text("")
        run()
        self.assertTrue(self.stream["truncated"])

    def test_invalid_jump_and_model_change(self):
        self.file.write_text(
            self.start
            + token(2, 4)
            + line(3, type="model_rerouted", to_model="unknown")
            + token(4, 5)
        )
        cm.scan(self.file, self.stream, {"a": row(1)}, {}, 30)
        self.assertEqual(cm.rollup(self.state)[0], {})
        self.assertEqual(self.stream["gaps"], ["a"])

    def test_hook_and_session_never_add(self):
        _, e = receipts.normalize(
            "codex",
            {
                "hook_event_name": "PostModelRequest",
                "token_usage": counts(1),
                "service_tier": "default",
                "session_id": "private",
                "request_id": "r",
                "turn_id": "secret",
                "model": cm.MODEL,
                "reasoning_effort": "max",
                "status": "completed",
            },
            {cm.MODEL: {"client": "codex"}},
        )
        self.assertNotIn("secret", str(e))
        calls = [("a", e)] * 2
        cm.record(
            self.stream.setdefault("bins", {}),
            ["other"],
            "max",
            "standard",
            V,
            "session",
            0,
        )
        streams = {e["thread"]: self.stream}
        bins, gaps = cm.hook_bins(calls, streams)
        self.assertEqual(next(iter(bins.values()))["events"], 1)
        self.assertFalse(gaps)
        cm.record(self.stream["bins"], ["a"], "max", "standard", V, "session", 0)
        self.assertEqual(cm.hook_bins(calls, streams), ({}, []))
        self.assertEqual(cm.hook_bins([("a", {**e, "attempt": None})], {}), ({}, ["a"]))

    def test_linked_threads_and_refresh(self):
        base = self.root / ".codex"
        (base / "sessions").mkdir(parents=True)
        db = sqlite3.connect(base / "state_5.sqlite")
        db.executescript(
            "create table threads (id text,rollout_path text,created_at int);create table thread_spawn_edges (parent_thread_id text,child_thread_id text);insert into thread_spawn_edges values ('t','child')"
        )
        (self.root / "receipts").mkdir()
        rows = []
        for t in ["t", "u", "child", "unlinked"]:
            f = base / "sessions" / (t + ".jsonl")
            f.write_text(self.start + token(2, 1))
            db.execute("insert into threads values(?,?,1)", (t, str(f)))
            if t in ("t", "u"):
                rows.append(row(t))
                (self.root / "receipts" / (t + ".jsonl")).write_text(
                    json.dumps({"event": "task", "at": 1, "thread": receipts.digest(t)})
                )
                (self.root / "receipts" / (t + ".jsonl")).chmod(0o600)
        db.commit()
        db.close()
        main.write(self.root / cm.FILE, self.state)
        for i in range(2):
            _, d, s = cm.refresh(
                self.root, self.root, rows, {}, 30, main.write, home=self.root
            )
            self.assertEqual(s["levels"]["high"]["events"], 3)
            self.assertTrue(d["t.1"]["partial"])
            self.assertFalse(d["u.1"]["partial"])
        text = (self.root / cm.FILE).read_text()
        self.assertNotIn(".jsonl", text)
        self.assertNotIn("unlinked", text)
        (self.root / "paused").touch()
        cm.refresh(self.root, self.root, rows, {}, 35, main.write, home=self.root)
        self.assertEqual(text, (self.root / cm.FILE).read_text())

    def test_optional_estimate(self):
        def snap(n):
            return {
                "threadUsage": {
                    "threadId": "T",
                    "groups": [
                        {
                            "model": cm.MODEL,
                            "reasoningEffort": "high",
                            "estimatedUsageCreditsMicros": n,
                        }
                    ],
                }
            }

        self.assertIsNone(cm.snapshot(snap(1), "wrong"))
        r = {**row(1), "periods": [[1, None]], "end": None}
        with patch.object(cm, "probe", side_effect=[snap(30), snap(42), {}]) as p:

            def sample():
                cm.sample_thread(self.stream, "T", {"a": r}, 21, "fake", self.root)

            sample()
            sample()
            r["end"] = 20
            sample()
            self.assertEqual(self.stream["estimates"]["a"], {"high": 12})
            r["end"] = 21
            sample()
            self.assertEqual(p.call_count, 3)
            self.assertEqual(self.stream["rpc"], "unavailable")

    def test_two_complete_cycles_not_partial(self):
        s = {}
        cm.advance(s, quote(0, 10), 0)
        for t in range(10, 10 + cm.WEEK * 3 + 1, 3600):
            cm.advance(s, quote(t, 10 + ((t - 10) // cm.WEEK + 1) * cm.WEEK), t)
        self.assertFalse(s["past"][0]["complete"])
        self.assertEqual(s["completed"], 2)
        self.assertFalse(any(k in s for k in ("dispatch", "promote")))
        s = {}
        cm.advance(s, quote(0, 10), 0)
        cm.advance(s, quote(10, 10 + cm.WEEK), 10)
        cm.advance(s, quote(4500, 10 + cm.WEEK), 4500)
        self.assertFalse(s["window"]["full"])
        cm.advance(s, quote(0, 9), 6000)
        self.assertEqual(s["window"]["reset"], 10 + cm.WEEK)

    def test_learning_independent_and_frozen(self):
        rows = [row(i) for i in range(3)]
        state = {
            "since": 21,
            "at": 25,
            "window": {"reset": 500},
            "seed": {},
            "reference": {},
        }

        def add(r):
            cm.record(state["seed"], [cm.key(r)], "high", "standard", V, "session", 0)

        for r in rows:
            add(r)
            state["reference"][cm.key(r)] = 1
        new = {**row(4), "start": 23, "end": None, "result": "pending"}
        rows.append(new)
        old = copy.deepcopy(rows)
        l, d, s = cm.compare(state, rows, True)
        self.assertEqual(rows, old)
        pred = d["4.1"]["baseline"]
        self.assertEqual(pred["baseline_pp"], 4)
        self.assertEqual(pred["shadow_pp"], 2.875)
        self.assertIsNone(l.predict("build", "medium", "xhigh", 4)["shadow_pp"])
        new.update(
            end=35,
            result="pass",
            meter_closed=True,
            opening={"at": 23, "week": 80},
            latest={"at": 36, "week": 78},
        )
        add(new)
        _, d, s = cm.compare(state, rows, True)
        self.assertEqual(s["observational"]["n"], 1)
        self.assertEqual(s["calibration_n"], 4)
        self.assertEqual(s["confirmed"]["n"], 0)
        new["overlap"] = True
        self.assertEqual(cm.compare(state, rows)[2]["observational"]["n"], 0)
        new.update(week_pp=3, usage_source="reported")
        _, d, s = cm.compare(state, rows, True)
        self.assertEqual(d["4.1"]["baseline"], pred)
        self.assertEqual(s["by_cycle"]["500"]["verified"]["shadow_mae"], 0.125)
        self.assertEqual(s["by_effort"]["high"]["baseline_mae"], 1)
        self.assertEqual(cm.compare(state, [])[2]["confirmed"]["n"], 1)
        new.update(size="large")
        self.assertEqual(cm.compare(state, rows, True)[2]["confirmed"]["n"], 0)
        new.update(start=1, end=None)
        state["predictions"] = {}
        self.assertEqual(cm.compare(state, rows, True)[2]["frozen"], 0)

    def test_five_levels_and_week_boundaries(self):
        for i, e in enumerate(cm.EFFORTS):
            cm.record(
                self.state.setdefault("seed", {}),
                [str(i)],
                e,
                "standard",
                V,
                "session",
                500,
            )
        cm.record(
            self.state["seed"], ["2"], "xhigh", "standard", V, "session", 500 + cm.WEEK
        )
        cm.record(self.state["seed"], ["3", "5"], "max", "standard", V, "shared", 500)
        m = cm.compare(self.state, [])[2]
        self.assertEqual(
            set(m["levels"]), {"medium", "high", "xhigh", "max", "persistent"}
        )
        self.assertEqual(m["meter_by_cycle"]["500"]["levels"]["xhigh"]["events"], 1)
        self.assertEqual(m["meter_by_cycle"]["500"]["shared"]["max"]["events"], 1)
        self.assertEqual(m["partial"], 3)

    def test_verified_basis_and_weak_evidence(self):
        rows = [{**row(i), "week_pp": 2, "usage_source": "reported"} for i in range(4)]
        for r in rows:
            cm.record(
                self.state.setdefault("seed", {}),
                [cm.key(r)],
                "high",
                "standard",
                V,
                "session",
                500,
            )
        rows[-1]["ambiguous_thread"] = True
        l, d, m = cm.compare(self.state, rows)
        self.assertEqual(m["factor_basis"], "verified")
        self.assertEqual(m["calibration_n"], 3)
        self.assertEqual(d["0.1"]["estimate_pp"], 2)
        self.assertIsNone(d["3.1"]["estimate_pp"])
        self.assertIsNone(l.predict("review", "medium", "high", 4)["shadow_pp"])

    def test_corrupt_stream_does_not_stop_others(self):
        bad = self.root / "bad.jsonl"
        bad.write_text(self.start + token(2, 1)[:-5] + "\n")
        self.file.write_text(self.start + token(2, 1))
        files = {
            "a": (bad, "alpha", {"1.1": row(1)}, False),
            "b": (self.file, "beta", {"2.1": row(2)}, False),
        }
        rows = [row(1), row(2)]
        with patch.object(cm, "thread_index", return_value=files):
            cm.collect(self.state, self.root, self.root, rows, 22, self.root, None)
        _, d, m = cm.compare(self.state, rows)
        self.assertTrue(d["1.1"]["partial"])
        self.assertFalse(d["2.1"]["partial"])
        self.assertEqual(m["levels"]["high"]["total"], 120)
        rows[1]["tokens_observed"] = 135
        self.assertTrue(cm.compare(self.state, rows)[1]["2.1"]["partial"])
