"""Simulated F1-F8/W6. No real identities, wallet control changes or requests."""

from collections import Counter
from copy import deepcopy
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from simulated_fixtures import D, F, Z, M, NOW, Simulated, DURATION, SLOTS, GO, od
from fleet_proofs import allocation, matrix
from receipts import bound_model, same_binding


class FleetProofs(Simulated):
    def test_f8_exact_bindings(self):
        cells = matrix(self.host, NOW)
        self.assertEqual(len(cells), 15)
        for slot in SLOTS:
            supported = (
                (D, Z, M) if slot == "omp" else (D,) if slot == "go03" else (D, M)
            )
            for model in (D, Z, M):
                self.assertEqual(cells[slot, model].protected, model in supported)
                path = od(slot, model).binding
                self.assertTrue(same_binding(path, "astergate-local/" + model))
                self.assertEqual(bound_model(path), model)
            for bad in (F, "kimi-k3.2-flash", "claude-sonnet-5.6", ""):
                self.assertFalse(
                    same_binding("astergate-local/" + bad, od(slot, D).binding)
                )
                self.assertIsNone(
                    allocation(cells, bad, SLOTS, finite_grants=GO, now=NOW)["slot"]
                )

    def test_w6_every_supported_cell_requires_all_four_projections(self):
        h = self.host
        for key, original in list(h.proofs.items()):
            slot, model = key
            for group in "IERS":
                for field in (None, "pin", "at", "expires"):
                    broken = deepcopy(original)
                    if field is None:
                        del broken[group]
                    elif field == "pin":
                        broken[group]["pin"] = dict(
                            broken[group]["pin"], generation="wrong"
                        )
                    else:
                        broken[group][field] = NOW - 121
                    h.proofs[key] = broken
                    self.assertFalse(
                        matrix(h, NOW)[key].simulatable, (key, group, field)
                    )
            for group, field, value in (
                ("E", "funding", "wallet"),
                ("E", "paid_fallback", True),
                ("E", "overage_allowed", True),
                ("E", "active", False),
                ("E", "covered", False),
                ("I", "revoked", True),
                ("R", "max_attempts", 2),
                ("R", "targets", []),
                ("R", "targets", [{}, {}]),
                ("R", "model_fallback", True),
                ("R", "fallback_on", ["paid"]),
                ("R", "retry_enabled", True),
                ("S", "wallet", 1),
                ("S", "extra", 1),
                ("S", "gift", 1),
                ("S", "response_model", F),
                ("S", "invoice_request", "other"),
                ("S", "egress", 2),
                ("S", "invoice_units", 2),
                ("S", "complete", False),
                ("E", "kind", "go_standard" if slot == "omp" else "ultra_unlimited"),
            ):
                broken = deepcopy(original)
                broken[group][field] = value
                h.proofs[key] = broken
                self.assertFalse(matrix(h, NOW)[key].simulatable, (key, group, field))
            h.proofs[key] = original
            with patch.dict(h.slots[slot]["bindings"], {model: "astergate-local/" + F}):
                self.assertFalse(matrix(h, NOW)[key].simulatable)
        with patch.object(h, "read", side_effect=OSError):
            self.assertFalse(any(c.protected for c in matrix(h, NOW).values()))
        self.assertFalse(h.upstream.calls)

    def test_w6_term_and_preview_risk_are_separate(self):
        h = self.host
        bill = h.proofs["omp", D]["E"]
        for start, ok in (
            (NOW + 1, False),
            (NOW, True),
            (NOW - DURATION + 1, True),
            (NOW - DURATION, False),
        ):
            with patch.dict(bill, start=start, end=start + DURATION):
                self.assertEqual(matrix(h, NOW)["omp", D].protected, ok)
        for age, expected in ((119, True), (120, True), (121, False)):
            self.assertEqual(matrix(h, NOW + age)["omp", D].protected, expected)
        for version in (1, 2):
            for field in (
                "enforcement_scope",
                "wallet_charge_blocked",
                "overage_blocked",
            ):
                with patch.dict(bill, guard_version=version, apiWalletEnabled=True):
                    if version == 1:
                        for name in (
                            "enforcement_scope",
                            "wallet_charge_blocked",
                            "overage_blocked",
                        ):
                            del bill[name]
                    else:
                        del bill[field]
                    cell = matrix(h, NOW)["omp", D]
                    self.assertTrue(cell.risk_warning)
                    self.assertTrue(cell.simulatable)
                    self.assertFalse(cell.protected)
                    del bill["apiWalletEnabled"]
                    self.assertEqual(
                        matrix(h, NOW)["omp", D].risk_warning, "wallet_unknown"
                    )
                    bill["apiWalletEnabled"] = False
                    self.assertEqual(matrix(h, NOW)["omp", D].protected, version == 1)

    def test_snapshot_shape_and_crossed_go_metadata_simulated(self):
        # Rounded synthetic projection of the five slot shapes. No live tags or dates.
        h = self.host
        for slot, left, reset, default in zip(
            (*GO, "omp"),
            ("64.86", "99.96", "65.03", "62.44", "99.95"),
            (9000, 5000, 2400, 6000, None),
            (F, D, F, F, F),
        ):
            h.usage[slot]["windows"]["week"]["left"] = left
            if reset:
                h.usage[slot]["windows"]["short"].update(left="100", reset=NOW + reset)
            else:
                del h.usage[slot]["windows"]["short"]
                h.usage[slot]["applicable"]["short"] = "not_applicable"
            self.assertEqual(
                same_binding("astergate-local/" + default, od(slot).binding),
                slot == "go03",
            )
        for method, gateway in (
            ("operator", "go02"),
            ("independent", "go04"),
            ("operator", "go04"),
        ):
            with patch.dict(h.slots["go02"], gateway=gateway, method=method):
                self.assertFalse(matrix(h, NOW)["go02", D].simulatable)
        h.slots["go02"].update(gateway="go04", method="operator")
        h.slots["go04"].update(gateway="go02", method="prefix")
        h.slots["go03"]["workspace"] = h.slots["go05"]["workspace"]
        for slot in GO:
            self.assertFalse(matrix(h, NOW)[slot, D].simulatable)

    def test_f1_to_f7_weights_redistribution_and_recovery_time(self):
        index = matrix(self.host, NOW)
        for down in (None, *SLOTS):
            active = set(SLOTS) - {down}
            credits = {}
            counts = Counter()
            for _ in range(sum(60 if s == "omp" else 10 for s in active)):
                result = allocation(
                    index, D, active, finite_grants=GO, now=NOW, credits=credits
                )
                credits = result["credits"]
                counts[result["slot"]] += 1
            self.assertEqual(counts, {s: 60 if s == "omp" else 10 for s in active})
        result = allocation(index, D, [], now=NOW, recoveries=[NOW + 3, NOW + 2])
        self.assertEqual(
            (result["status"], result["earliest_recovery"]), ("wait", NOW + 2)
        )
        self.assertEqual(sum(result["weights"].values()), 0)
        self.assertIsNone(allocation(index, D, GO, now=NOW)["slot"])
        for model in (D, Z, M):
            result = allocation(index, model, ["omp"], now=NOW)
            self.assertEqual(result["slot"], "omp")
            self.assertEqual(
                (result["capacity"]["queue"], result["capacity"]["model_queue"]),
                (16, 8),
            )
