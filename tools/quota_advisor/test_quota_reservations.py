"""Simulated W1-W3. Subprocesses share the physical ledger, not a Python lock."""

from itertools import product
import json
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from simulated_fixtures import Simulated, NOW, sample
from quota_windows import project, check_cost
from reservations import cancel, settle, sent, Store
import main


def costs(pool="codex", value="0.01"):
    return {pool: dict(week=value, short=value)}


class Waterline(Simulated):
    def test_w1_all_cross_products_and_cost(self):
        for pool in self.host.usage:
            for a, b in product(("19.99", "19.99999", "20", "20.01", "80"), repeat=2):
                v = project(self.data(), pool, sample(pool, a, b), NOW)
                self.assertEqual(v["worker"], a >= "20" and b >= "20")
                self.assertTrue(v["bot"])
                for cost in ("0", "0.01", "0.02"):
                    check_cost(v, "bot", costs(pool, cost)[pool])
                    ok = min(a, b) >= "20" and (
                        cost == "0"
                        or min(a, b) == "80"
                        or (min(a, b) == "20.01" and cost == "0.01")
                    )
                    if ok:
                        check_cost(v, "worker", costs(pool, cost)[pool])
                    else:
                        with self.assertRaises(ValueError):
                            check_cost(v, "worker", costs(pool, cost)[pool])
        for left, band in (("20", "critical"), ("40", "value"), ("60", "normal")):
            self.assertEqual(
                project(self.data(), "codex", sample("codex", left), NOW)["band"], band
            )

    def test_w2_invalid_missing_skew_reset_stale(self):
        def view(row, now=NOW):
            return project(self.data(), "codex", row, now)

        for age, ok in ((-1, False), (119, True), (120, True), (121, False)):
            self.assertEqual(view(sample("codex", at=NOW - age))["bot"], ok)
        for value in (True, -1, 101, 20.0, "NaN", "Infinity", "0.0000000000001"):
            self.assertFalse(view(sample("codex", value))["bot"])
        for window in ("week", "short"):
            for field in ("reset", "seq", "left"):
                row = sample("codex")
                del row["windows"][window][field]
                self.assertFalse(view(row)["bot"])
            row = sample("codex")
            row["windows"][window]["reset"] = NOW
            self.assertFalse(view(row)["bot"])
            del row["windows"][window]
            self.assertFalse(view(row)["bot"])
            row["applicable"][window] = "not_applicable"
            self.assertEqual(view(row)["bot"], window == "short")
        for field, value in (
            ("blocked", True),
            ("error", True),
            ("source", "manual"),
            ("applicable", {}),
        ):
            self.assertFalse(view(dict(sample("codex"), **{field: value}))["valid"])

    def test_w3_process_race_crash_and_dedup(self):
        script = """
import os,sys
sys.path.insert(0,sys.argv[1])
from simulated_fixtures import NOW,sample
from reservations import Store,reserve
store=Store(sys.argv[2])
with store.transaction() as data:
    try:
        ok=reserve(data,sys.argv[3],"worker",{"codex":sample("codex","20.03")},
             {"codex":dict(week="0.01",short="0.01")},NOW)
        if sys.argv[3]=="crash":
            os._exit(3)
        print(int(ok))
    except ValueError:
        print(0)
"""

        def child(name):
            return subprocess.Popen(
                [
                    sys.executable,
                    "-IB",
                    "-c",
                    script,
                    str(Path(__file__).resolve().parent),
                    str(self.store.root),
                    name,
                ],
                stdout=subprocess.PIPE,
                cwd=self.workspace,
            )

        crashed = child("crash")
        crashed.communicate(timeout=10)
        self.assertEqual(crashed.returncode, 3)
        children = [child(str(i)) for i in range(4)]
        self.assertEqual(sum(int(c.communicate(timeout=10)[0]) for c in children), 3)
        self.assertTrue(all(c.returncode == 0 for c in children))
        data = self.data()
        self.assertEqual(len(data["reservations"]), 3)
        key = next(iter(data["reservations"]))
        self.assertFalse(
            self.store.reserve(key, "worker", data["observed"], costs(), NOW)
        )
        self.assertEqual(
            project(data, "codex", data["observed"]["codex"], NOW)["minimum"], "20.00"
        )
        with self.assertRaises(FileExistsError):
            Store(self.store.root).initialize()

    def test_w3_multi_pool_unknown_settlement_reset(self):
        samples = self.host.usage
        self.host.exhaust("parent")
        with self.assertRaises(ValueError):
            self.store.reserve("bad", "worker", samples, costs() | costs("parent"), NOW)
        self.assertFalse(self.data()["reservations"])
        samples["codex"]["windows"]["short"]["reset"] = NOW + 2
        self.store.reserve("release", "worker", samples, costs(), NOW)
        with self.store.transaction() as data:
            cancel(data, "release")
        pool = samples["codex"]
        self.store.reserve("sent", "worker", samples, costs(), NOW)
        with self.store.transaction() as data:
            sent(data, "sent", samples, NOW)
            data["reservations"]["sent"]["status"] = "unknown"
            with self.assertRaises(ValueError):
                cancel(data, "sent")
        pool["at"] = NOW + 2
        pool["windows"]["short"].update(reset=NOW + 300, left="100")

        def view():
            return project(self.data(), "codex", pool, NOW + 2)["windows"]

        self.assertEqual(view()["short"]["net"], "99.99")
        with self.store.transaction() as data:
            settle(data, "sent", {"codex": dict(short=2, week=2)}, NOW + 2)
        self.assertEqual(view()["short"]["net"], "100")
        self.assertEqual(view()["week"]["net"], "89.99")
        pool["windows"]["week"].update(seq=2, left="89.99")
        self.assertEqual(view()["week"]["net"], "89.99")
        pool["windows"]["week"].update(seq=0, left="100")
        self.assertFalse(view())

    def test_precheck_readonly_automation_and_event(self):
        now = int(time.time())
        samples = {
            "agy": sample("agy", "0", at=now),
            "codex": sample("codex", "20.01", at=now),
        }
        self.store.reserve("held", "worker", samples, costs(), now)
        path = self.workspace / "snapshot.json"
        path.write_text(
            json.dumps(
                dict(
                    schema="agentos.windows/v3",
                    simulated=True,
                    pools=samples,
                    wallet_previews={"omp": {"glm-5.4": True}},
                )
            )
        )
        path.chmod(0o600)

        def snapshot():
            return {
                p: (p.stat().st_mtime_ns, p.read_bytes())
                for p in self.workspace.parent.rglob("*")
                if p.is_file()
            }

        before = snapshot()
        for alias in ("precheck", "--precheck"):
            args = [
                alias,
                "--role",
                "worker",
                "--level",
                "L3",
                "--priority",
                "P0",
                "--initiator-pool",
                "agy",
                "--json",
            ]
            cmd = [sys.executable, "-IB", main.__file__, *args]
            missing = json.loads(subprocess.check_output(cmd, cwd=self.workspace))
            self.assertFalse(missing["ledger_available"])
            report = json.loads(
                subprocess.check_output(
                    [
                        *cmd,
                        "--state-dir",
                        str(self.store.root),
                        "--snapshot",
                        str(path),
                    ],
                    cwd=self.workspace,
                )
            )
            self.assertTrue(report["initiator_pool_exhausted_but_detectable"])
            self.assertEqual(report["pools"]["codex"]["minimum"], "20.00")
            self.assertEqual(report["action"], "checkpoint_and_reselect")
            self.assertIn("wallet_enabled", report["risk_warning"])
            self.assertEqual(len(report["dashboard"]["fleet"]), 15)
            self.assertFalse(report["execution_allowed"])
        self.assertEqual(before, snapshot())
