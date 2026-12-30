"""Offline authenticated-source substitutes through the real calculation path."""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import display
import fleet
import hybrid
import main
import plan_only
from receipts import UNLIMITED
from test_opendesign_guardrails import binding, channel, iso
from unlimited_verifier import DURATION, IDENTITY


class SyntheticSource:
    def __init__(self, now):
        self.pins, self.bills, self.routes = {}, {}, {}
        for model in UNLIMITED:
            pin = self.pins[model] = dict(
                workspace="test-space",
                account_id="test-member",
                slot="omp",
                credential_generation="g1",
                exact_model=model,
                pool_id="unlimited",
                policy_version="p1",
                client_binding=binding(model),
                upstream_origin="https://provider.invalid",
                path="/v1/messages",
            )
            preview = dict(
                schemaVersion=1,
                workspaceId=pin["workspace"],
                workspaceMemberId=pin["account_id"],
                modelId=model,
                generatedAt=iso(now),
                modelCovered=True,
                funding="coding_plan",
                fundingCheck="available",
                taskCheck="ready",
                apiWalletEnabled=False,
                codingPlan=dict(
                    workspaceId=pin["workspace"],
                    eligible=True,
                    tier="ultra_200",
                    generatedAt=iso(now),
                    windows=[
                        dict(
                            durationSeconds=604800,
                            resetsAt=iso(now + 60000),
                            remainingCredits="90",
                            limitCredits="100",
                            usedCredits="10",
                        )
                    ],
                ),
            )
            self.bills[model] = dict(
                {k: pin[k] for k in IDENTITY},
                preview=preview,
                guard_version=1,
                overage_allowed=False,
                unlimited_entitlement_active=True,
                entitlement_start=now - 60,
                entitlement_end=now - 60 + DURATION,
                expires_at=now + 180,
            )
            path = dict(
                pin,
                max_attempts=1,
                retry_enabled=False,
                model_fallback=False,
                fallback_on=[],
            )
            self.routes[model] = dict(
                path,
                paths=[path.copy(), path.copy()],
                channel=channel(),
                expires_at=now + 150,
            )

    def pin(self, slot, model):
        return self.pins[model]

    def billing(self, slot, model):
        return self.bills[model]

    def route(self, slot, model):
        return self.routes[model]


class Admission(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.od = self.root / "opendesign"
        (self.od / "profile").mkdir(parents=True)
        self.now = int(time.time())
        self.model = UNLIMITED[0]
        self.source = SyntheticSource(self.now)
        self.conf = dict(
            runtime="synthetic",
            roles=str(self.root / "roles.json"),
            desk=str(self.root),
            models={},
        )
        main.write(self.od / "profile/config.json", {})
        main.write(
            self.od / "target.json", dict(workspace="test-space", model=fleet.MODEL)
        )
        main.write(
            self.od / "fleet.json",
            dict(ultra_match=fleet.identity("test-space"), active_go=[]),
        )
        main.write(
            self.root / "roles.json",
            dict(
                spaces={
                    "AgentOS": dict(
                        builder=dict(agents=["omp"], native=True, worktrees=[])
                    )
                }
            ),
        )
        main.write(
            self.root / "routing.json",
            dict(
                review_at=self.now + 10000,
                models={
                    m: dict(
                        client="omp",
                        bindings=[binding(m)],
                        pools=["omp"],
                        efforts=[],
                        scores=dict.fromkeys(hybrid.AXES, 80),
                    )
                    for m in UNLIMITED
                },
            ),
        )
        self.enterContext(patch("time.time", return_value=self.now))
        self.enterContext(patch.object(main, "probe", side_effect=self.runtime))
        for target in ("socket.socket.connect", "subprocess.Popen", "decision.request"):
            mock = self.enterContext(
                patch(target, side_effect=AssertionError("external operation"))
            )
            self.addCleanup(mock.assert_not_called)

    def runtime(self, argv, root, seconds):
        self.assertEqual(argv, ["synthetic", "status"])
        return dict(
            agents=[
                dict(
                    id="omp",
                    registered=True,
                    installed=True,
                    preference=True,
                    binding=dict(model=binding(self.model), effort="high"),
                )
            ],
            spaces=[
                dict(
                    id="AgentOS",
                    enabled=True,
                    agents=["omp"],
                    read=True,
                    root="~/synthetic",
                )
            ],
        )

    def calculate(self, quota=False):
        self.conf["models"]["omp"] = binding(self.model)
        argv = (
            ["quota"]
            if quota
            else [
                "route",
                "AgentOS",
                "--type",
                "build",
                "--model",
                self.model,
                "--select",
                "one",
                "--require",
                "omp",
                "--no-score",
            ]
        )
        args = main.parser().parse_args([*argv, "--cached"])
        main.write(self.root / "settings.json", self.conf)
        return main.run(args, self.root, source=self.source)

    def denied(self):
        result = self.calculate()["selection"]
        self.assertEqual(result["status"], "wait", result)
        self.assertFalse(result["selected"])
        self.assertFalse(self.calculate(True)["opendesign_policy"]["protected"])

    def allowed(self, version=1):
        data = self.calculate()
        result = data["selection"]
        self.assertEqual(result["status"], "ok", result)
        self.assertFalse(result["execution_allowed"])
        self.assertEqual(result["selected"][0]["parts"][0]["model"], self.model)
        self.assertIn(f"Vela v{version} + AsterGate", display.summary(data))
        policy = self.calculate(True)["opendesign_policy"]
        self.assertTrue(policy["protected"])
        self.assertEqual(result["until"], policy["expires"])
        self.assertNotIn("test-member", json.dumps(data))
        return policy["expires"]

    def test_automatic_choice_and_provider_failure(self):
        self.conf["models"]["omp"] = binding(self.model)
        args = main.parser().parse_args(
            [
                "route",
                "AgentOS",
                "--type",
                "build",
                "--select",
                "one",
                "--cached",
                "--no-score",
            ]
        )
        chosen = main.calculate(args, self.root, self.conf, source=self.source)[
            "selection"
        ]
        self.assertEqual(chosen["status"], "ok", chosen)
        self.assertEqual(chosen["selected"][0]["parts"][0]["model"], self.model)
        with patch.object(
            self.source, "billing", side_effect=OSError("private-diagnostic")
        ):
            self.denied()
            self.assertNotIn("private-diagnostic", json.dumps(self.calculate()))

    def test_rotation_during_selection(self):
        original = main.selection.recommend

        def rotate(*args, **kwargs):
            result = original(*args, **kwargs)
            self.assertEqual(result["status"], "ok")
            self.source.pins[self.model]["credential_generation"] = "g2"
            return result

        with patch.object(main.selection, "recommend", side_effect=rotate):
            self.denied()

    def test_exact_bindings_and_revocation(self):
        for self.model in UNLIMITED:
            self.assertEqual(self.allowed(), self.now + 120)
        self.source.bills[self.model]["unlimited_entitlement_active"] = False
        self.denied()
        self.model = UNLIMITED[0]
        self.allowed()

    def test_contracts(self):
        bill = self.source.bills[self.model]
        raw = bill["preview"]
        for value in (True, None, 0):
            raw["apiWalletEnabled"] = value
            self.denied()
        raw["apiWalletEnabled"] = True
        bill.update(
            guard_version=2,
            enforcement_scope="per_request",
            overage_blocked=True,
            wallet_charge_blocked=True,
        )
        self.allowed(2)
        for k, v in (
            ("enforcement_scope", "workspace"),
            ("wallet_charge_blocked", False),
            ("overage_blocked", 1),
            ("overage_allowed", True),
            ("entitlement_start", self.now),
            ("workspace", "other"),
            ("account_id", "other"),
            ("exact_model", UNLIMITED[1]),
        ):
            with self.subTest(k=k), patch.dict(bill, {k: v}):
                self.denied()
        with patch.dict(raw, wallet_charge_blocked=False):
            self.denied()
        for k in ("apiWalletEnabled", "modelId", "workspaceId", "workspaceMemberId"):
            with patch.dict(raw, {k: None}):
                self.denied()
        with patch.dict(bill):
            del bill["entitlement_end"]
            self.denied()

    def test_route_matrix(self):
        route = self.source.routes[self.model]
        for target in (route, route["paths"][-1]):
            for k, v in (
                ("credential_generation", "g2"),
                ("pool_id", "go"),
                ("slot", "go04"),
                ("account_id", "other"),
                ("workspace", "other"),
                ("policy_version", "p2"),
                ("client_binding", "vendor/" + self.model),
                ("path", "/other"),
                ("upstream_origin", "https://other.invalid"),
                ("max_attempts", 2),
                ("retry_enabled", True),
                ("model_fallback", True),
                ("fallback_on", ["429"]),
            ):
                with self.subTest(k=k), patch.dict(target, {k: v}):
                    self.denied()
        for k, v in (
            ("paths", []),
            ("paths", [{}]),
            ("channel", None),
            ("expires_at", self.now),
        ):
            with patch.dict(route, {k: v}):
                self.denied()
        with patch.dict(route):
            del route["channel"]
            self.denied()
        self.source.routes[self.model] = None
        self.denied()

    def test_clock_and_rotation(self):
        bill = self.source.bills[self.model]
        route = self.source.routes[self.model]
        bill["expires_at"] = self.now + 40
        self.assertEqual(self.allowed(), self.now + 40)
        route["expires_at"] = self.now + 20
        self.assertEqual(self.allowed(), self.now + 20)
        bill.update(
            entitlement_end=self.now + 10, entitlement_start=self.now + 10 - DURATION
        )
        self.assertEqual(self.allowed(), self.now + 10)
        inv = main.inventory(self.conf, self.root, source=self.source)
        self.assertEqual(len(inv["od_index"]), 3)
        proof = inv["od_routes"]["omp"]
        row = inv["od_preview"]
        self.assertIsNotNone(plan_only.decision(row, proof.model, self.now + 10, proof))
        self.source.pins[self.model]["credential_generation"] = "g2"
        self.assertIn("轮换", plan_only.decision(row, proof.model, self.now, proof))
        self.denied()

    def test_reissued_proof_does_not_match_old_row(self):
        self.allowed()
        first = main.inventory(self.conf, self.root, source=self.source)
        for obj in (
            self.source.pins[self.model],
            self.source.bills[self.model],
            self.source.routes[self.model],
            *self.source.routes[self.model]["paths"],
        ):
            obj["credential_generation"] = "g2"
        second = main.inventory(self.conf, self.root, source=self.source)
        old = first["od_preview"]
        proof = second["od_routes"]["omp"]
        self.assertNotEqual(old["scope"], proof.scope)
        self.assertIsNotNone(plan_only.decision(old, proof.model, self.now, proof))
        self.allowed()

    def test_no_disk_grant_or_cross_workspace(self):
        self.allowed()
        main.write(self.root / "recommendations.json", self.calculate(True))
        main.write(self.od / "fleet.json", dict(ultra_match=fleet.identity("other")))
        self.denied()
        main.write(
            self.od / "fleet.json", dict(ultra_match=fleet.identity("test-space"))
        )
        self.source = None
        self.denied()
