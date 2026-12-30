"""Isolated multi-account tests. No workspace credentials or internet."""

import hashlib
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import enroll_go
import fleet
import main
import policy
from plan_only import Protection


class Fleet(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "opendesign"
        self.root.mkdir()
        self.now = int(time.time())
        self.q = {}
        self.inv = {
            "clients": {
                "omp": {"matches": True, "model": "astergate-local/" + fleet.MODEL}
            }
        }
        self.proofs = {}
        for i, s in enumerate(fleet.SLOTS):
            d = self.root if s == "omp" else self.root / s
            (d / "profile").mkdir(parents=True)
            # Legacy monitor fixtures keep the shared default binding.
            model = fleet.MODEL if s == "omp" else fleet.scoped_model(s)
            main.write(
                d / "target.json",
                {"workspace": s, "model": model, "matched": True},
            )
            main.write(d / "profile/config.json", "fixture")
            row = {
                "model": model,
                "tier": "go" if s != "omp" else "ultra_200",
                "workspace_tag": fleet.identity(s),
                "at": self.now,
                "generated": self.now,
                "ttl": 120,
                "week": 80,
                "reset": self.now + 86400,
                "source": "vela",
                "funding": "coding_plan",
                "eligible": True,
                "covered": True,
                "check": "available",
                "task_check": "ready",
                "guard_version": 1,
                "wallet_enabled": False,
                "scope": "fixture-" + s,
                "windows": [{"seconds": 604800, "remaining": 80, "limit": 100}],
            }
            if s != "omp":
                row.update(short=60, short_reset=self.now + 1000 + i * 50)
            self.q[s] = row
            self.proofs[s] = Protection(
                row["scope"],
                "astergate-local/" + row["model"],
                self.now,
                self.now + 30,
                1,
                1,
                True,
                "coding_plan",
            )
        main.write(self.root / "fleet.json", {"ultra_match": fleet.identity("omp")})

    def views(self):
        spec = fleet.register(self.root, self.q, None)
        return fleet.overview(self.q, self.inv, spec, self.now)

    def test_unconfirmed_binding_and_wallet_preview(self):
        main.write(
            self.root / "go02/target.json",
            {
                "workspace": "go02",
                "model": fleet.MODEL,
                "enrollment": "device",
            },
        )
        self.q["go02"]["wallet_enabled"] = True
        self.q["go03"].pop("wallet_enabled")
        self.q["go04"]["at"] -= 300
        self.inv["od_protections"] = self.proofs
        rows, routes = self.views()
        self.assertEqual(rows[0]["route"], "—")
        self.assertEqual(rows[0]["binding"], "待核对")
        self.assertEqual(
            [r["api_wallet_preview"] for r in rows],
            ["已启用", "未知", "未知", "已关闭", "已关闭"],
        )
        self.assertEqual(set(routes), {"go05", "omp"})
        html = fleet.table({"opendesign_accounts": rows})
        self.assertIn("通过路由核验 2/5", html)
        self.assertIn("API 钱包预查", html)

    def test_gateway_labels_are_independent_of_login_slots(self):
        labels = {k: fleet.identity("key-" + k) for k in fleet.GO}
        reviews = {
            fleet.identity("go04"): {"method": "prefix", "fingerprint": labels["go03"]},
            fleet.identity("go03"): {"method": "prefix", "fingerprint": labels["go02"]},
        }
        manifest = {
            "prefix_checks": labels,
            "workspace_checks": reviews,
            "ultra_match": fleet.identity("omp"),
        }
        main.write(self.root / "fleet.json", manifest)
        for slot, key in (("go04", "go03"), ("go03", "go02")):
            main.write(
                self.root / slot / "target.json",
                {
                    "workspace": slot,
                    "model": fleet.scoped_model(key),
                    "enrollment": "device",
                },
            )
        jobs = {}
        spec = fleet.register(self.root, self.q, jobs)
        self.assertNotIn("go04", self.q)
        self.assertNotIn("go03", self.q)
        for slot, key in (("go04", "go03"), ("go03", "go02")):
            row = dict(
                self.q["go02"],
                workspace_tag=fleet.identity(slot),
                model=fleet.scoped_model(key),
            )
            with patch.object(fleet, "vela", return_value={"omp": row}):
                self.q.update(jobs[(slot,)]())
        rows, routes = fleet.overview(self.q, self.inv, spec, self.now)
        self.assertEqual(routes, {})
        self.assertEqual(
            [r["gateway"] for r in rows], ["—", "Go 02", "Go 03", "—", "多用途"]
        )
        self.assertEqual(rows[2]["route"], "1214")
        self.assertEqual(rows[2]["reason"], "非当前模型")
        self.assertEqual(rows[1]["route"], "默认 / 1214")
        self.assertNotIn(labels["go03"], fleet.table({"opendesign_accounts": rows}))

    def test_crossed_gateway_not_usable(self):
        spec = fleet.register(self.root, self.q, None)
        self.assertEqual(spec["omp"]["models"], fleet.UNLIMITED)
        spec["go02"]["gateway"], spec["go04"]["gateway"] = "go04", "go02"
        self.inv["od_protections"] = self.proofs
        _, routes = fleet.overview(self.q, self.inv, spec, self.now)
        self.assertFalse({"go02", "go04"} & routes.keys())

    def test_ambiguous_or_rotated_key_cannot_bind(self):
        labels = {k: fleet.identity("key-" + k) for k in fleet.GO}
        reviews = {
            fleet.identity("go04"): {"method": "prefix", "fingerprint": labels["go02"]}
        }
        manifest = {"prefix_checks": labels, "workspace_checks": reviews}
        self.assertEqual(fleet.reviewed_gateway(manifest, "go04"), "go02")
        self.assertIsNone(fleet.reviewed_gateway(manifest, "go05"))
        reviews[fleet.identity("go02")] = {
            "method": "operator",
            "fingerprint": labels["go02"],
        }
        self.assertIsNone(fleet.reviewed_gateway(manifest, "go04"))
        reviews.pop(fleet.identity("go02"))
        labels["go05"] = labels["go02"]
        self.assertIsNone(fleet.reviewed_gateway(manifest, "go04"))
        labels.clear()
        self.assertIsNone(fleet.reviewed_gateway(manifest, "go04"))

    def test_operator_mapping_is_display_only(self):
        key = fleet.identity("key")
        main.write(
            self.root / "fleet.json",
            {
                "prefix_checks": {"go04": key},
                "workspace_checks": {
                    fleet.identity("go02"): {"fingerprint": key, "method": "operator"}
                },
            },
        )
        self.inv["od_protections"] = self.proofs
        rows, routes = self.views()
        self.assertEqual(rows[0]["gateway"], "Go 04")
        self.assertEqual(rows[0]["binding"], "用户确认")
        self.assertNotIn("go02", routes)

    def test_explicit_proof_per_slot(self):
        rows, routes = self.views()
        self.assertEqual(len(rows), 5)
        self.assertEqual(routes, {})
        self.inv["od_protections"] = self.proofs
        self.inv["od_routes"] = self.views()[1]
        self.assertNotIn("go03", self.inv["od_routes"])

        def pick():
            return policy.suggest("batch", self.inv, self.q, self.now, pin="omp").get(
                "opendesign_slot"
            )

        self.assertEqual(pick(), "go02")
        self.q["go02"]["short"] = 1
        self.assertEqual(pick(), "go04")
        self.q["go04"]["wallet_enabled"] = True
        self.assertEqual(pick(), "go05")
        self.q["go05"]["error"] = self.now
        self.assertEqual(pick(), "omp")
        self.q["omp"]["week"] = 0
        self.assertIsNone(pick())

    def test_mismatched_and_expired_proofs(self):
        self.inv["od_protections"] = {"go02": self.proofs["go04"]}
        self.assertFalse(self.views()[1])
        self.inv["od_protections"] = self.proofs
        self.now += 40
        self.assertFalse(self.views()[1])

    def test_duplicate_missing_and_changed(self):
        main.write(
            self.root / "go02/target.json",
            {"workspace": "go04", "model": fleet.MODEL, "matched": True},
        )
        (self.root / "go05/profile/config.json").unlink()
        self.q["go03"]["workspace_tag"] = "wrong"
        rows, _ = self.views()
        self.assertEqual(
            [r["state"] for r in rows],
            ["重复空间", "缺少读数", "重复空间", "待授权", "有效"],
        )
        self.assertEqual(list(self.q), ["omp"])

    def test_slot_cache_and_separation(self):
        jobs = {}
        fleet.register(self.root, self.q, jobs)
        self.assertEqual(len(jobs), 4)

        def sample(d, binary):
            self.assertEqual(binary, self.root / "vela")
            if d.name == "go03":
                raise ValueError()
            return {"omp": dict(self.q[d.name], week=70)}

        with patch.object(fleet, "vela", side_effect=sample) as probe:
            main.collect(self.q, jobs)
            probe.assert_not_called()
            result = main.collect(self.q, jobs, True)
        self.assertIn("error", result["go03"])
        self.assertEqual(result["go05"]["week"], 70)
        self.assertEqual(result["omp"]["week"], 80)

    def test_enrollment(self):
        fingerprint = hashlib.sha256(b"abcde").hexdigest()
        manifest = {"prefix_checks": {"go02": fingerprint}}
        self.assertEqual(enroll_go.match(manifest, "abcde"), "go02")
        manifest["prefix_checks"]["go03"] = fingerprint
        for val in ("abcde", "any-other", "abcdf"):
            with self.assertRaises(enroll_go.Stop):
                enroll_go.match(manifest, val)
        with self.assertRaises(enroll_go.Stop):
            enroll_go.verify(self.root, self.base, "omp", "go02")
        stage = self.base / "stage"
        stage.mkdir()
        (self.root / "go02").rename(self.base / "detached")
        snapshot = {
            "workspaceId": "new",
            "billing": {"billingState": "active", "planId": "go"},
        }
        with (
            patch.object(enroll_go, "probe", return_value=snapshot),
            patch.object(
                fleet,
                "vela",
                return_value={
                    "omp": dict(self.q["go02"], workspace_tag=fleet.identity("new"))
                },
            ),
        ):
            self.assertEqual(
                enroll_go.verify(self.root, stage, "new", "go02")["week"], 80
            )
            snapshot["billing"]["planId"] = "ultra_200"
            with self.assertRaises(enroll_go.Stop):
                enroll_go.verify(self.root, stage, "new", "go02")

    def test_roster_excludes_removed_account(self):
        manifest = {
            "active_go": ["go03", "go04", "go05"],
            "prefix_checks": {"go02": hashlib.sha256(b"abcde").hexdigest()},
        }
        main.write(self.root / "fleet.json", manifest)
        self.inv["od_protections"] = self.proofs
        jobs = {}
        slots = fleet.register(self.root, self.q, jobs)
        rows, routes = fleet.overview(self.q, self.inv, slots, self.now)
        self.assertEqual(list(slots), ["go03", "go04", "go05", "omp"])
        self.assertNotIn(("go02",), jobs)
        self.assertNotIn("go02", self.q)
        self.assertNotIn("go02", routes)
        self.assertTrue((self.root / "go02/target.json").exists())
        with self.assertRaises(enroll_go.Stop):
            enroll_go.match(manifest, "abcde")
        html = fleet.table({"opendesign_accounts": rows})
        self.assertIn("额度有效 4/4", html)
        self.assertNotIn("Go 02", html)
        self.assertEqual(fleet.active_go({"active_go": ["unsupported"]}), ())

    def test_free_workspace_not_counted(self):
        (self.root / "go02/target.json").unlink()
        main.write(self.root / "go02.status", "free_confirmed")
        rows, routes = self.views()
        self.assertEqual(rows[0]["state"], "上次核验为 Free")
        self.assertNotIn("go02", self.q)
        self.assertNotIn("go02", routes)
        self.assertNotIn("week", rows[0])

    def test_render_and_pin(self):
        main.write(self.base / "settings.json", {"desk": str(self.base)})
        main.write(self.base / "quota.json", self.q)
        with (
            patch.object(main, "inventory", return_value=self.inv),
            patch.object(main, "collect", return_value=self.q),
        ):
            for cmd in (
                ["quota"],
                ["route", "--type", "batch", "--cached", "--require", "omp"],
            ):
                data = main.run(main.parser().parse_args(cmd), self.base)
                if cmd[0] == "route":
                    self.assertEqual(data["selection"]["status"], "wait")
                    continue
                self.assertEqual(len(data["opendesign_accounts"]), 5)
                self.assertFalse(data["opendesign_policy"]["protected"])
                self.assertIsNone(data.get("recommendation"))
        for page in ("额度面板.html", "额度与推荐.html"):
            text = (self.base / page).read_text()
            self.assertIn("额度有效 5/5", text)
            self.assertIn("Go 03", text)
            self.assertNotIn("fixture-", text)
            self.assertNotIn(fleet.identity("go02"), text)
