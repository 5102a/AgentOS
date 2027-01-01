"""Synthetic wire fixtures only. Run python3 -B -m unittest discover -s tests."""

import json
import unittest
from copy import deepcopy
from pathlib import Path

from examples.orca_preview import ADVISORY, HARD, preview

ASTRA = "gpt-6.3-astra"
NEON = "gemini-4-neon"
HELIUM = "gemini-helium"
AGY_EFFORTS = ("medium", "high", "xhigh")
THIRD_PARTY = ("claude-opus-5-5", "claude-sonnet-5-5")


def example(client="codex", model=ASTRA, effort="xhigh"):
    """Reproduce the projection shared by selected.parts and planning.ranked."""
    part = {
        "client": client,
        "model": model,
        "effort": effort,
        "scope": "full",
        "pool": client,
        "capacity": "ample",
        "projected": {"week": 60, "short": 42},
    }
    rank = dict(
        deepcopy(part), rank=1, basis="screened", vendor="openai" if client == "codex" else "google"
    )
    planning = {
        "mode": "one",
        "kind": "build",
        "target": 1,
        "status": "recommended",
        "admission_status": "ok",
        "admission_shortfall": 0,
        "shortfall": 0,
        "execution_allowed": False,
        "automatic_substitution": False,
        "excluded_vendors": [],
        "ranked": [rank],
        "alternatives": [],
    }
    selection = {
        "mode": "one",
        "count": 1,
        "status": "ok",
        "shortfall": 0,
        "until": 1120,
        "wait": None,
        "blocked": {},
        "selected": [{"band": "available", "preference": None, "parts": [part]}],
        "planning": planning,
    }
    route = {
        "schema": "agentos.route/v1",
        "mode": "observe",
        "route_id": 7,
        "at": 1000,
        "scope": "project",
        "kind": "build",
        "execution_allowed": False,
        "execution_blockers": list(ADVISORY),
        "selection": selection,
    }
    return {
        "route": route,
        "now": 1010,
        "expected_scope": {
            "scope": "project",
            "external_authorized": True,
            "worktree_isolated": True,
        },
        "verified_catalog": [
            {
                "client": client,
                "model": model,
                "effort": effort,
                "provider_model_id": model,
                "provider_effort": effort,
            }
        ],
    }


def fields(case):
    route = case["route"]
    selection = route["selection"]
    planning = selection["planning"]
    plan = selection["selected"][0]
    return route, selection, planning, plan, plan["parts"][0], planning["ranked"][0]


def native_claude(model=THIRD_PARTY[0]):
    case = example("claude", model, "high")
    for row in fields(case)[4:]:
        row.update(
            agent="claude",
            source="native",
            supplier="anthropic",
            vendor="anthropic",
            account_tag="a" * 64,
            gateway=None,
            simulated=False,
            entitlement="subscription",
            funding="subscription",
        )
    case["verified_catalog"][0]["native"] = {
        "account_tag": "a" * 64,
        "at": 999,
        "until": 1120,
        "official_subscription": True,
        "active": True,
        "authenticated": True,
        "no_overage": True,
        "api_helper": False,
        "api_key": False,
        "proxy": False,
        "endpoint_override": False,
    }
    return case


class PreviewTests(unittest.TestCase):
    def check(self, case, allowed=False):
        original = deepcopy(case)
        out = preview(**case)
        self.assertEqual(case, original)
        self.assertEqual(out["schema"], "agentos.orca.preview/v1")
        self.assertIs(out["execution_allowed"], False)
        self.assertIs(out["dispatch"], False)
        self.assertEqual(bool(out["hard_blockers"]), not allowed)
        self.assertEqual(out["candidate"] is not None, allowed)
        json.dumps(out, allow_nan=False)
        return out

    def test_claude_requires_current_independent_native_binding(self):
        for model in THIRD_PARTY:
            out = self.check(native_claude(model), True)
            self.assertEqual(
                out["candidate"], {"agent": "claude", "model": model, "effort": "high"}
            )
            self.assertNotIn("a" * 64, json.dumps(out))
        case = native_claude()
        for index in range(6):
            conflict = native_claude()
            fields(conflict)[index]["apiKeyHelper"] = "helper"
            self.check(conflict)
        proof = case["verified_catalog"][0].pop("native")
        for row in fields(case)[4:]:
            row.update(native=proof)
        self.check(case)
        for key, value in proof.items():
            invalid = (None, not value, int(value)) if type(value) is bool else (None, "invalid")
            for replacement in invalid:
                case = native_claude()
                data = case["verified_catalog"][0]["native"]
                if replacement is None:
                    del data[key]
                else:
                    data[key] = replacement
                self.check(case)
        for override in (
            {"until": 1010},
            {"until": 1119},
            {"at": 1011},
            {"account_tag": "b" * 64},
            {"helper": True},
        ):
            case = native_claude()
            case["verified_catalog"][0]["native"].update(override)
            self.check(case)
        for key, value in {
            "account_tag": "b" * 64,
            "gateway": "other",
            "source": "api",
            "entitlement": "wallet",
            "agent": "antigravity",
            "supplier": "other",
            "simulated": True,
            "pool": "third",
            "api_helper": True,
            "apiKeyHelper": "helper",
            "endpoint_override": True,
            "proxy": True,
        }.items():
            for index in (4, 5):
                case = native_claude()
                fields(case)[index][key] = value
                self.check(case)
        case = native_claude()
        for row in fields(case)[4:]:
            row["effort"] = "max"
        case["verified_catalog"][0].update(effort="max", provider_effort="max")
        self.check(case)

    def test_native_conflicts_anywhere_on_the_selected_path(self):
        for index in range(6):
            for key, value in (
                ("no_overage", False),
                ("official_subscription", False),
                ("authenticated", False),
                ("active", False),
                ("extra_usage", True),
                ("wallet_enabled", True),
                ("warnings", ["unverified"]),
                ("source", "third"),
                ("gateway", "other"),
            ):
                case = native_claude()
                fields(case)[index][key] = value
                self.check(case)
        case = native_claude()
        case["route"]["chain"] = [{"client": "other", "warnings": ["declined"]}]
        self.check(case, True)

    def test_mixed_catalog_matches_only_selected_identity(self):
        other = native_claude(THIRD_PARTY[1])["verified_catalog"][0]
        other["native"]["account_tag"] = "b" * 64
        for case in (example(), native_claude()):
            case["verified_catalog"].append(other)
            self.check(case, True)
        for key, value in (
            ("official_subscription", False),
            ("no_overage", False),
            ("vendor", "google"),
            ("source", "third"),
            ("account_tag", "b" * 64),
            ("authenticated", False),
        ):
            case = native_claude()
            fields(case)[3][key] = value
            self.check(case)

    def test_observe_authorization_and_exact_text(self):
        for blockers in ([], *([b] for b in ADVISORY), list(ADVISORY), list(reversed(ADVISORY))):
            case = example()
            case["route"]["execution_blockers"] = blockers
            out = self.check(case, True)
            self.assertEqual(out["advisory_blockers"], blockers)
            self.assertEqual(out, preview(**case))
        for flag in ("external_authorized", "worktree_isolated"):
            for invalid in (False, 1, "true", None):
                case = example()
                case["expected_scope"][flag] = invalid
                case["route"][flag] = True
                self.check(case)

    def test_trusted_scope_is_closed(self):
        # L1: the coordinator scope is a closed object; unknown fields are overreach
        # even when the preview would never read them (wallet, credits, proofs).
        for extra in (
            {"useG1Credits": True},
            {"wallet_enabled": True},
            {"funding": "wallet"},
            {"paid_fallback": True},
            {"dispatch": True},
            {"attestation_expires_at": 900},
            {"proof": "manual"},
            {"author_vendor": "google"},
            {"scope_override": "project"},
        ):
            with self.subTest(extra=extra):
                case = example()
                case["expected_scope"].update(extra)
                out = self.check(case)
                self.assertIn("scope_overreach", out["hard_blockers"])
                self.assertIsNone(out["candidate"])
        for lone, value in (("author", "codex"), ("author_model", ASTRA)):
            case = example()
            case["expected_scope"][lone] = value
            self.assertIn("author_or_vendor", self.check(case)["hard_blockers"])
        case = example()
        case["expected_scope"].update(author="codex", author_model=ASTRA)
        self.check(case, True)

    def test_l1_l2_counterexamples_stay_read_only(self):
        # L2: expired proofs, wallet/funding ambiguity, inexact or unauthorized model
        # IDs, exhausted concurrency and manual snapshots never yield a candidate.
        mutations = (
            (lambda c: c.update(now=1120), "invalid_window"),
            (lambda c: c.update(now=999), "invalid_window"),
            (lambda c: c["expected_scope"].update(wallet_enabled=True), "scope_overreach"),
            (lambda c: c["route"]["selection"].update(funding="wallet"), "policy"),
            (lambda c: c["route"]["selection"]["planning"].update(useG1Credits=True), "policy"),
            (lambda c: c.update(verified_catalog=[]), "unverified_pair"),
            (
                lambda c: fields(c)[1]["blocked"].update({ASTRA: "并发已耗尽"}),
                "quota_or_policy",
            ),
            (lambda c: fields(c)[4].update(capacity="exhausted"), "quota_or_policy"),
            (lambda c: fields(c)[3].update(band="exhausted"), "quota_or_policy"),
            (lambda c: c["route"].update(origin="manual-snapshot"), "history"),
            (
                lambda c: c["route"]["execution_blockers"].append(
                    "本地快照不可用，仅提供订阅目录建议"
                ),
                "本地快照不可用，仅提供订阅目录建议",
            ),
        )
        for mutate, code in mutations:
            with self.subTest(code=code):
                case = example()
                mutate(case)
                out = self.check(case)
                self.assertIn(code, out["hard_blockers"])
                self.assertIsNone(out["candidate"])
                self.assertIs(out["execution_allowed"], False)
                self.assertIs(out["dispatch"], False)
        for client, model in (
            ("omp", "deepseek-v4.1-flash"),
            ("omp", "deepseek-v4.1-flash-1214"),
            ("omp", "kimi-k3.2-flash-eco"),
            ("omp", "kimi-k3.2-flash-eco-1214"),
            ("agy", "kimi-k3.2-flash-eco"),
            ("codex", "gpt-6.3-astra-1214"),
        ):
            with self.subTest(client=client, model=model):
                out = self.check(example(client, model))
                self.assertIn("unsupported_binding", out["hard_blockers"])
                self.assertIsNone(out["candidate"])

    def test_all_hard_and_unknown_blockers(self):
        for b in (
            *HARD,
            "额度读数无效",
            "工作区读取未开放 ",
            "角色未开放原生调用。",
            "",
            [],
            None,
            0,
        ):
            with self.subTest(blocker=b):
                case = example()
                case["route"]["execution_blockers"].append(b)
                out = self.check(case)
                self.assertEqual(out["advisory_blockers"], list(ADVISORY))
                self.assertIn(b if b in HARD else "unknown_execution_blocker", out["hard_blockers"])
        case = example()
        case["route"]["mode"] = "execute"
        out = self.check(case)
        self.assertEqual(out["advisory_blockers"], [])
        self.assertIn(ADVISORY[0], out["hard_blockers"])

    def test_no_identity_or_history_bypass(self):
        for key, values in {
            "route_id": [0, -1, True, 1.0, "1", None],
            "schema": ["agentos.route/v2"],
            "mode": ["one", "online"],
            "history_error": [True, False],
            "events": [[], [{}]],
            "origin": ["request"],
            "options": [[]],
            "history": [{}],
            "execution_allowed": [True, 0],
            "execution_blockers": [None, "工作区读取未开放", {}],
            "scope": ["generic", "task", None],
            "kind": ["decision", "unknown", "local", "media"],
        }.items():
            for value in values:
                with self.subTest(field=key, value=value):
                    case = example()
                    case["route"][key] = value
                    self.check(case)
        case = example()
        case["route"]["scope"] = case["expected_scope"]["scope"] = "generic"
        self.check(case)
        case["route"]["scope"] = case["expected_scope"]["scope"] = "task"
        self.check(case, True)

    def test_window_is_half_open(self):
        for now in (1000, 1119.99, 1120, 999, -1, True, "1010", float("nan"), float("inf")):
            case = example()
            case["now"] = now
            self.check(case, now in (1000, 1119.99))
        for value in ("1120", False, None, float("nan"), -1, 10**400):
            case = example()
            fields(case)[1]["until"] = value
            self.check(case)
            case = example()
            case["route"]["at"] = value
            self.check(case)

    def test_wait_is_a_score(self):
        for wait, pref, allowed in (
            (None, None, True),
            (0, 2, True),
            (98, 100, True),
            (0, 1.99, False),
            (98.1, 100, False),
            (0, None, False),
            (None, 100, False),
            (100, 102, False),
            (False, 50, False),
            (-1, 10, False),
            (25, "27", False),
            (float("nan"), 10, False),
        ):
            with self.subTest(wait=wait, preference=pref):
                case = example()
                _, selection, _, plan, *_ = fields(case)
                selection["wait"], plan["preference"] = wait, pref
                self.check(case, allowed)

    def test_hold_wait_partial_and_gaps(self):
        for level, field in (
            (0, "kind"),
            (0, "status"),
            (1, "status"),
            (2, "status"),
            (2, "admission_status"),
        ):
            case = example()
            fields(case)[level][field] = "hold"
            self.assertIn("hold", self.check(case)["hard_blockers"])
        for status in ("wait", "partial", "future"):
            for gap in (0, 1):
                case = example()
                _, s, p, *_ = fields(case)
                s.update(status=status, shortfall=gap)
                p.update(admission_status=status, admission_shortfall=gap)
                out = self.check(case)
                self.assertEqual(out["shortfall"], gap)
                self.assertEqual(out["ranked"][0]["model"], ASTRA)
        for level, field in (
            (1, "shortfall"),
            (2, "shortfall"),
            (2, "admission_shortfall"),
            (2, "final_shortfall"),
            (1, "visual_shortfall"),
        ):
            for value in (1, -1, False, None):
                case = example()
                fields(case)[level][field] = value
                self.check(case)

    def test_codex_exact_pairs_ignore_defaults(self):
        for effort in ("medium", "high", "xhigh", "max", "persistent", "low"):
            case = example(effort=effort)
            case["route"]["runtime_default"] = "high"
            allowed = effort not in ("persistent", "low")
            out = self.check(case, allowed)
            if allowed:
                self.assertEqual(
                    out["candidate"], {"agent": "codex", "model": ASTRA, "effort": effort}
                )
        for key, value in (
            ("provider_model_id", "other"),
            ("provider_effort", "high"),
            ("effort", "max"),
            ("model", HELIUM),
            ("client", "agy"),
            ("extra", True),
        ):
            case = example()
            case["verified_catalog"][0][key] = value
            self.check(case)
        for catalog in ([], None, {}, example()["verified_catalog"] * 2):
            case = example()
            case["verified_catalog"] = catalog
            self.check(case)

    def test_agy_explicit_pairs_only(self):
        catalog = [
            example("agy", model, effort)["verified_catalog"][0]
            for model in (NEON, HELIUM)
            for effort in AGY_EFFORTS
        ]
        for model in (HELIUM, NEON):
            for effort in AGY_EFFORTS:
                case = example("agy", model, effort)
                only = case["verified_catalog"][0]
                case["verified_catalog"] = catalog
                self.assertEqual(
                    self.check(case, True)["candidate"],
                    {
                        "agent": "antigravity",
                        "model": model,
                        "effort": effort,
                    },
                )
                case["verified_catalog"] = [record for record in catalog if record != only]
                self.check(case)
                case["verified_catalog"] = [*catalog, only]
                self.check(case)
                case["verified_catalog"] = []
                self.check(case)
            for effort in ("low", "max", "persistent", "XHigh", "Extra", ""):
                self.check(example("agy", model, effort))

    def test_agy_exact_provider_id_and_effort(self):
        for provider in (
            *THIRD_PARTY,
            "synthetic.provider",
            "gemini-4-helium",
            "gemini-helium-high",
            "gemini-4-neon-high",
            "gemini-helium-xhigh",
            NEON,
            "--agent",
            "@worker",
            "x y",
            ASTRA,
        ):
            case = example("agy", HELIUM, "high")
            case["verified_catalog"][0]["provider_model_id"] = provider
            self.check(case)
        case = example("agy", HELIUM)
        case["verified_catalog"][0]["provider_effort"] = "high"
        self.check(case)
        case = example("agy", NEON)
        case["verified_catalog"].append(dict(case["verified_catalog"][0], model=HELIUM))
        self.check(case)
        self.check(example("agy", ASTRA))
        self.check(example("codex", NEON))

    def test_agy_does_not_identify_a_vendor_or_pool(self):
        for model in (*THIRD_PARTY, "gemini-unknown", "unknown"):
            case = example("agy", model, "high")
            _, selection, planning, _, part, rank = fields(case)
            part["vendor"] = rank["vendor"] = "google"
            self.check(case)
            selection["mode"] = planning["mode"] = "panel"
            planning["packet"] = {"seats": [part]}
            out = self.check(case)
            for seats in (out["seats"], out["ranked"], out["packet"]["seats"]):
                self.assertIsNone(seats[0]["vendor"])
                self.assertIsNone(seats[0]["model"])
            part["pool"] = rank["pool"] = "third"
            part["vendor"] = rank["vendor"] = "anthropic"
            self.check(case)
        for key, value in (
            ("pool", "third"),
            ("vendor", "anthropic"),
            ("provider_model_id", THIRD_PARTY[0]),
            ("provider_effort", "medium"),
            ("useG1Credits", True),
        ):
            case = example("agy", NEON)
            for row in fields(case)[4:]:
                row[key] = value
            out = self.check(case)
            if key in ("pool", "vendor", "provider_model_id"):
                self.assertIsNone(out["ranked"][0]["vendor"])

    def test_funding_on_selected_native_path(self):
        for base in (example(), example("agy", NEON), native_claude()):
            for index in range(6):
                for change in (
                    {"no_overage": False},
                    {"entitlement": "wallet"},
                    {"paid_fallback": True},
                    {"useG1Credits": True},
                    {"fallback": True},
                ):
                    case = deepcopy(base)
                    fields(case)[index].update(change)
                    self.check(case)
            for index in (0, 1):
                case = deepcopy(base)
                fields(case)[index]["chain"] = [dict(fields(case)[4], no_overage=False)]
                self.check(case)
            base["route"]["chain"] = [dict(fields(base)[4], account_tag="other", funding="wallet")]
            self.check(base, True)

    def test_no_substitution(self):
        for client in ("omp", "vela", "claude", "unknown"):
            for model in (ASTRA, "deepseek-v4.1-flash-1214", "deepseek-v4.1-flash", "kimi"):
                case = example(client, model)
                case["route"]["selection"]["candidates"] = example()["route"]["selection"][
                    "selected"
                ]
                self.check(case)
        for key in (
            "recommendation_only",
            "automatic_substitution",
            "retry",
            "dispatch",
            "wallet_enabled",
            "paid_fallback",
            "confirmation_required",
            "isolated",
        ):
            for row in range(6):
                case = example()
                fields(case)[row][key] = True
                self.check(case)

    def test_review_author_and_vendor(self):
        case = example()
        route, _, planning, *_ = fields(case)
        route["kind"] = planning["kind"] = "review"
        self.check(case)
        case["expected_scope"]["author"] = "agy"
        self.check(case)
        planning["excluded_vendors"] = ["google"]
        self.check(case)
        for model in (*THIRD_PARTY, ASTRA, "unknown", None, []):
            case["expected_scope"]["author_model"] = model
            self.assertIn("author_or_vendor", self.check(case)["hard_blockers"])
        case["expected_scope"]["author_model"] = NEON
        self.check(case, True)
        planning["excluded_vendors"].append("openai")
        self.check(case)
        for author in ("codex", "omp", None, "unknown"):
            case["expected_scope"]["author"] = author
            planning["excluded_vendors"] = ["google"]
            self.check(case)

    def test_agy_independent_review_requires_known_author_and_exclusion(self):
        case = example("agy", HELIUM)
        route, selection, planning, *_ = fields(case)
        route["kind"] = planning["kind"] = "review"
        case["expected_scope"].update(author="codex", author_model=ASTRA)
        planning["excluded_vendors"] = ["openai"]
        self.check(case, True)
        for row in (route, selection, planning):
            for key, value in (
                ("author", "agy"),
                ("author_model", NEON),
                ("author_vendor", "google"),
            ):
                row[key] = value
                self.check(case)
                del row[key]
        planning["excluded_vendors"] = []
        self.check(case)
        case["expected_scope"].update(author="agy", author_model=NEON)
        self.check(case)
        planning["excluded_vendors"] = ["google"]
        self.check(case)
        case["expected_scope"]["author_model"] = THIRD_PARTY[0]
        planning["excluded_vendors"] = ["anthropic"]
        self.check(case)

    def test_rank_must_equal_screened_part(self):
        for key, value in {
            "rank": 2,
            "client": "agy",
            "effort": "high",
            "model": HELIUM,
            "role": "other",
            "pool": "agy",
            "vendor": "google",
            "capacity": "tight",
            "fit": 99,
            "scope": "key",
            "basis": "conditional",
            "seat": "B1",
            "projected": {"week": 60},
        }.items():
            with self.subTest(field=key):
                case = example()
                fields(case)[5][key] = value
                self.check(case)
        for key, value in (
            ("scope", "key"),
            ("pool", "agy"),
            ("capacity", "unknown"),
            ("scope", "implementation"),
            ("stage", "final"),
        ):
            case = example()
            for row in fields(case)[4:]:
                row[key] = value
            self.check(case)

    def test_quota_and_blocked_alternatives(self):
        for key in (ASTRA, "codex", ASTRA + "@codex", "persistent", NEON):
            case = example()
            fields(case)[1]["blocked"][key] = "窗口无效或余量不足"
            self.check(case, key in ("persistent", NEON))
        for projected in (
            {},
            {"short": 100},
            {"week": -1},
            {"week": 101},
            {"week": 10, "short": False},
            {"week": float("nan")},
            {"week": 10},
        ):
            for client, model in (("codex", ASTRA), ("agy", HELIUM)):
                case = example(client, model)
                for row in fields(case)[4:]:
                    row["projected"] = projected
                self.check(case, projected == {"week": 10} and client == "codex")

    def test_no_planning_or_standby_promotions(self):
        for level, field, value in (
            (2, "requested_effort", "high"),
            (2, "requested_model", HELIUM),
            (2, "mode", "team"),
            (2, "kind", "local"),
            (2, "alternatives", [{}]),
            (1, "standbys", [{}]),
            (2, "standbys", [{}]),
            (2, "target", 2),
            (1, "count", 2),
            (1, "selected", []),
            (3, "parts", []),
            (2, "ranked", []),
            (3, "band", "partial"),
            (2, "status", "conditional"),
            (2, "status", "alternative_only"),
            (2, "status", "incompatible"),
            (5, "basis", "alternative"),
            (5, "basis", "packet"),
        ):
            with self.subTest(level=level, field=field):
                case = example()
                fields(case)[level][field] = value
                self.check(case)
        for idx, key in ((1, "selected"), (2, "ranked"), (3, "parts")):
            case = example()
            fields(case)[idx][key] *= 2
            self.check(case)

    def test_multi_seats_and_auto(self):
        for mode in ("top", "team", "auto", "panel", "future"):
            case = example()
            _, s, p, plan, _, rank = fields(case)
            s["mode"] = p["mode"] = mode
            self.check(case, mode == "auto")
            other = fields(example("agy", NEON))
            if mode == "top":
                s["selected"].append(other[3])
            else:
                plan["parts"].append(other[4])
            p["ranked"].append(dict(other[5], rank=2))
            out = self.check(case)
            self.assertEqual([r["model"] for r in out["seats"]], [ASTRA, NEON])
            self.assertEqual(out["ranked"][0]["model"], rank["model"])

    def test_panel_and_detached_packet_do_not_mix(self):
        case = example()
        _, s, p, _, part, rank = fields(case)
        s["mode"] = p["mode"] = "panel"
        part.update(seat="F1", stage="final")
        s.update(
            status="partial",
            panel={
                "execution_blockers": [*ADVISORY, HARD[-2]],
                "standbys": [{"seat": "B2"}],
                "initial_shortfall": 0,
                "final_shortfall": 0,
                "visual_shortfall": 1,
                "vendor_shortfall": 1,
                "total_shortfall": 0,
                "waves": [],
            },
        )
        rank.update(basis="packet", seat="B1")
        p["packet"] = {
            "status": "partial",
            "shortfall": 0,
            "initial_shortfall": 0,
            "final_shortfall": 1,
            "seats": [dict(rank, packet_only=True)],
            "waves": [["B1"]],
        }
        out = self.check(case)
        self.assertEqual(out["advisory_blockers"], list(ADVISORY))
        self.assertIn(HARD[-2], out["hard_blockers"])
        self.assertEqual(out["panel"]["visual_shortfall"], 1)
        self.assertEqual(out["panel"]["vendor_shortfall"], 1)
        self.assertEqual(out["panel"]["total_shortfall"], 0)
        self.assertEqual(out["packet"]["seats"][0]["vendor"], "openai")
        self.assertEqual(out["seats"][0]["seat"], "F1")
        self.assertEqual(out["packet"]["seats"][0]["seat"], "B1")
        self.assertEqual(out["packet"]["waves"], [["B1"]])
        self.assertEqual(out["packet"]["final_shortfall"], 1)
        self.assertNotIn("B2", json.dumps(out))

    def test_packet_markers_and_malformed_nested_blockers(self):
        for level in range(6):
            for marker in ("packet", "packet_only", "read_only_packet", "--read-only-packet"):
                case = example()
                fields(case)[level][marker] = True
                self.assertIn("packet", self.check(case)["hard_blockers"])
            if level:
                case = example()
                fields(case)[level]["execution_blockers"] = ["future"]
                self.check(case)

    def test_explicit_restrictions_must_not_be_lost(self):
        for level in range(6):
            for key, value in (
                ("status", "partial"),
                ("shortfall", 1),
                ("kind", "hold"),
                ("funding", "wallet"),
                ("hard_blockers", ["synthetic-secret"]),
            ):
                case = example()
                fields(case)[level][key] = value
                self.assertNotIn("synthetic-secret", json.dumps(self.check(case)))

    def test_schema_drift_and_redaction(self):
        for level in range(6):
            for key in fields(example())[level]:
                case = example()
                del fields(case)[level][key]
                with self.subTest(level=level, missing=key):
                    self.check(case)
        case = example()
        for row in fields(case):
            row.update(
                account="synthetic-secret",
                session="synthetic-secret",
                reason="synthetic-secret",
                role="synthetic-secret",
            )
        case["route"]["execution_blockers"].append("synthetic-secret")
        self.assertNotIn("synthetic-secret", json.dumps(self.check(case)))
        for invalid in (None, [], {}, True, "synthetic-secret"):
            case = example()
            case["route"] = invalid
            self.check(case)

    def test_documented_exchange(self):
        text = (Path(__file__).parents[1] / "docs" / "orca-preview.md").read_text()
        request, response = [json.loads(b.split("```")[0]) for b in text.split("```json\n")[1:]]
        self.assertEqual(self.check(request, True), response)
        self.assertEqual(request, example())
        for side, obj in (("input", request), ("output", response)):
            path = Path(__file__).parents[1] / "docs" / f"orca-preview.{side}.schema.json"
            schema = json.loads(path.read_text())
            self.assertEqual(set(schema["required"]), set(obj))
            self.assertEqual(set(schema["properties"]), set(obj))
            self.assertIs(schema["additionalProperties"], False)
        self.assertEqual(schema["$defs"]["advisory"]["enum"], list(ADVISORY))
        for blocker in HARD + ADVISORY:
            self.assertIn(f"`{blocker}`", text)


if __name__ == "__main__":
    unittest.main()
