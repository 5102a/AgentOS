"""Journal isolation and reporting with synthetic decisions only."""

import base64
import hashlib
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import display
import main
import route_log as log
import route_view
import test_hybrid


class Journal(unittest.TestCase):
    def setUp(self):
        self.env = test_hybrid.Shadow()
        self.addCleanup(self.env.doCleanups)
        self.env.setUp()
        self.root = self.env.root
        self.cmd = self.env.cmd
        self.ev = {
            "origin": "panel",
            "mode": "classic",
            "kind": "build",
            "options": [],
            "selected": [],
            "status": "wait",
            "task_key": "a" * 64,
            "at": self.env.now,
        }

    def history(self, *options):
        return self.cmd("recommend", "--history", *options)

    def test_queries_only_and_filters(self):
        for mode in ("one", "team", "top", "auto"):
            d = self.cmd(
                "recommend",
                "--scenario",
                "实现前端 SECRET_MARK",
                "--select",
                mode,
                "--no-score",
            )
            self.assertIn("route_id", d)
            self.assertNotIn("history_error", d)
        self.env.rec("--no-score")
        self.env.rec("--cached")
        self.env.rec("--local-only")
        self.cmd("quota", "--event")
        self.assertEqual(self.history("--limit", "1")["stats"]["total"], 5)
        one = self.history(
            "--select", "one", "--type", "build", "--focus", "frontend", "--days", "1"
        )
        self.assertEqual(one["stats"]["total"], 1)
        self.assertIn("frontend", one["events"][0]["axes"])
        self.assertEqual(self.history("--route-id", str(one["events"][0]["id"])), one)
        self.assertEqual(self.history("--origin", "trial")["events"], [])
        self.assertNotIn("SECRET_MARK", json.dumps(self.history()))
        self.assertNotIn(b"SECRET_MARK", (self.root / log.FILE).read_bytes())
        self.assertNotIn("SECRET_MARK", (self.env.desk / "路由历史.html").read_text())
        self.assertIn("路由历史.html", (self.env.desk / "额度与推荐.html").read_text())
        self.assertEqual((self.root / log.FILE).stat().st_mode & 0o077, 0)
        self.env.send.assert_not_called()

    def test_read_only(self):
        with (
            patch.object(main, "inventory", side_effect=AssertionError),
            patch.object(main, "collect", side_effect=AssertionError),
            patch.object(main, "write", side_effect=AssertionError),
        ):
            d = main.run(
                main.parser().parse_args(["recommend", "--history"]), self.root
            )
        self.assertEqual(d["stats"]["total"], 0)
        self.assertFalse((self.root / log.FILE).exists())

    def test_passive_dedup(self):
        with log.database(self.root, True) as db:
            self.assertTrue(log.save(db, self.ev))
            self.assertIsNone(
                log.save(
                    db,
                    {
                        **self.ev,
                        "at": self.env.now + 100,
                        "quota": {"agy": {"week": 95}},
                    },
                )
            )
            self.assertTrue(log.save(db, {**self.ev, "reason": "expired"}))
            self.assertTrue(log.save(db, {**self.ev, "round_start": self.env.now + 20}))
            self.assertTrue(log.save(db, {**self.ev, "origin": "request"}))
        self.assertEqual(self.history()["stats"]["origin"], {"panel": 3, "request": 1})

    def test_round_links_no_double_count(self):
        with log.database(self.root, True) as db:
            for offset in (-100, 1, 2, 10):
                log.save(
                    db, {**self.ev, "origin": "request", "at": self.env.now + offset}
                )
        a = {
            "task": self.ev["task_key"],
            "round": 2,
            "result": "pass",
            "start": self.env.now,
            "end": self.env.now + 10,
            "model": "a",
            "effort": "high",
            "reworks": 1,
            "seconds": 5,
            "week_pp": 0.4,
            "pool_draw_pp": 2,
        }
        rows = log.read(self.root, [a])
        self.assertEqual(log.stats(rows)["results"], {"pass": 1})
        self.assertEqual(sum("actual" in r for r in rows), 2)
        self.assertNotIn("pool_draw_pp", str(rows))
        self.assertNotIn(self.ev["task_key"], str(rows))
        for results in ([a, a], [{**a, "multiple": True}], [{**a, "end": None}]):
            self.assertEqual(log.stats(log.read(self.root, results))["rounds"], 0)

    def test_classic_and_cache(self):
        self.env.rec()
        self.env.rec()
        report = self.history()
        self.assertEqual(report["stats"]["judge"].get("D1.3 Ultra"), 1)
        self.assertEqual(report["stats"]["compared"], 2)
        self.assertEqual(report["stats"]["different"], 2)
        self.assertTrue(report["events"][0]["options"])
        self.assertEqual(report["events"][0]["baseline"], "codex")
        self.assertIn("agy", report["events"][0]["quota"])

    def test_import_limited_fields(self):
        old = {
            "at": self.env.now,
            "kind": "build",
            "hybrid": [["codex", "a", "full"]],
            "source": "D1.3 Ultra",
            "private": "NEVER_KEEP",
        }
        with log.database(self.root, True) as db:
            log.import_old(db, [old])
            log.import_old(db, [old])
        rows = self.history()["events"]
        self.assertEqual(len(rows), 1)
        self.assertNotIn("NEVER_KEEP", str(rows))
        self.assertEqual(log.stats(rows)["efforts"], {"未知": 1})
        self.assertFalse(rows[0]["comparison"])

    def test_trial_separate(self):
        row = log.record(
            {
                "kind": "build",
                "vela_comparison": {
                    "source": "D1.3 Ultra",
                    "ranking": [
                        {
                            "label": "glm-5.4 (Vela Ultra test, high requested, full)",
                            "local": 44,
                        }
                    ],
                },
            },
            {},
            None,
            {},
            self.env.now,
            10,
            "request",
        )
        self.assertFalse(log.members(row))
        self.assertEqual(row["origin"], "trial")
        self.assertEqual(row["status"], "comparison")

    def test_failures(self):
        with patch.object(log, "save", side_effect=OSError("private")):
            d = self.env.rec("--no-score")
        self.assertIn("first", d["hybrid"])
        self.assertTrue(d["history_error"])
        self.assertNotIn("private", display.summary(d))

    def test_html(self):
        page = route_view.page(
            [{**self.ev, "id": 5, "reason": "<script>unsafe</script>"}],
            display.STYLE,
            self.env.now,
        )
        self.assertNotIn("<script>unsafe", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn(
            "sha256-"
            + base64.b64encode(
                hashlib.sha256(route_view.SCRIPT.encode()).digest()
            ).decode(),
            page,
        )
        self.assertIn("尚无记录", route_view.page([], display.STYLE, self.env.now))
