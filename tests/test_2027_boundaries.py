"""Offline 2027 red-line audit checks. Run python3 -B -m unittest tests/test_2027_boundaries.py -v.

L1 scans this repository and its audit surface; L2 evaluates synthetic snapshots.
No network, no repository-external paths, no workstation state.
"""

import re
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DOC = REPO / "docs" / "2027-boundaries.md"
SURFACE = ("docs/2027-boundaries.md", "tests/test_2027_boundaries.py")
SKIP_DIRS = frozenset({".git", "target", "node_modules", "__pycache__", ".venv"})

OKR = "AOS-2027-OKR6"
PINNED_TAG = "v1.2.0"
PINNED_SHA = "d719212d9771ae366962d490f6b65d03672bdb90b406b8c780624fe1dff3ad9a"
QUARTERS = ("Q1", "Q2", "Q3", "Q4")
REDLINES = (
    "unified-board-p1-impl",
    "ticket-memory-mcp",
    "design-system-standards",
    "cross-machine-gate",
)
CELL_IDS = tuple(f"{quarter}.{redline}" for quarter in QUARTERS for redline in REDLINES)

WIRING_PATTERNS = {
    "frozen-feature-wiring": re.compile(r"unified[-_ ]?board", re.IGNORECASE),
    "mcp-write-wiring": re.compile(r"ticket[-_ ]?memory", re.IGNORECASE),
    "standard-second-copy": re.compile(r"design[-_ ]?system[-_ ]?standards", re.IGNORECASE),
    "cross-machine-executor": re.compile(
        r"cross[-_ ]?machine|remote[-_ ]?executor|ssh[-_ ]?exec|peer[-_ ]?host|\bbnd\b",
        re.IGNORECASE,
    ),
}
PRIVATE_PATH_PATTERNS = (
    re.compile("/" + "Users" + "/"),
    re.compile("/" + "home" + "/" + r"[A-Za-z0-9._-]+" + "/"),
    re.compile(r"[A-Za-z]:" + r"\\" + "Users"),
    re.compile(r"~" + r"/\."),
)
CREDENTIAL_PATTERNS = (
    re.compile(
        r"(?i)\b(?:api[_-]?key|secret|token|password|passwd|credential|bearer)\b"
        + r"\s*[:=]\s*"
        + r"[\"']?[A-Za-z0-9._-]{12,}"
    ),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bAKIA[A-Z0-9]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)


def iter_files(root):
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if SKIP_DIRS.intersection(rel.parts):
            continue
        yield rel, path


def read_text(path):
    return path.read_bytes().decode("utf-8", "ignore")


def scan_wiring(root, surface=()):
    """Report every rule hit outside the declared audit surface."""
    findings = []
    for rel, path in iter_files(root):
        name = rel.as_posix()
        if name in surface:
            continue
        haystack = f"{name}\n{read_text(path)}"
        for rule, pattern in WIRING_PATTERNS.items():
            if pattern.search(haystack):
                findings.append((rule, name))
    return findings


def scan_surface(root, surface):
    """Report private paths and credential shapes inside the audit surface."""
    findings = []
    for name in surface:
        text = read_text(root / name)
        for label, patterns in (
            ("private-path", PRIVATE_PATH_PATTERNS),
            ("credential", CREDENTIAL_PATTERNS),
        ):
            for pattern in patterns:
                if pattern.search(text):
                    findings.append((label, name))
    return findings


SOURCES = ("policy", "broker", "observed", "reported")
MAX_AGE = timedelta(days=90)
AS_OF = "2027-01-15T00:00:00+00:00"
FRESH = "2027-01-10T00:00:00+00:00"
STALE = "2026-09-01T00:00:00+00:00"
FUTURE = "2027-06-01T00:00:00+00:00"
REQUIRED_KINDS = {
    "unified-board-p1-impl": ("frozen_feature_wiring_added",),
    "ticket-memory-mcp": ("unapproved_mcp_wiring_added",),
    "design-system-standards": ("manifest_pin", "standard_copy_added"),
    "cross-machine-gate": ("cross_machine_code_added",),
}
VIOLATION_KINDS = {
    "unified-board-p1-impl": ("frozen_feature_wiring_added",),
    "ticket-memory-mcp": ("unapproved_mcp_wiring_added", "mcp_write_path_default_open"),
    "design-system-standards": ("standard_copy_added",),
}
STRUCTURED_FIELDS = {
    "manifest_pin": ("tag", "sha256"),
    "okr5_gate": ("consecutive_weeks", "threshold_pct", "met"),
    "approval": ("approved", "expires_at"),
}


def parse_time(text):
    if not isinstance(text, str):
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def payload(record):
    return tuple(
        sorted(
            (key, repr(value))
            for key, value in record.items()
            if key not in ("kind", "source", "observed_at")
        )
    )


def malformed(record):
    kind = record.get("kind")
    if kind not in STRUCTURED_FIELDS:
        value = record.get("value")
        return not isinstance(value, int) or isinstance(value, bool) or value < 0
    if any(field not in record for field in STRUCTURED_FIELDS[kind]):
        return True
    if kind == "manifest_pin":
        return not isinstance(record["tag"], str) or not isinstance(record["sha256"], str)
    if kind == "okr5_gate":
        weeks = record["consecutive_weeks"]
        pct = record["threshold_pct"]
        return not (
            isinstance(weeks, int)
            and not isinstance(weeks, bool)
            and isinstance(pct, int)
            and not isinstance(pct, bool)
            and isinstance(record["met"], bool)
        )
    return not isinstance(record["approved"], bool)


def verdict_for(redline, records, as_of):
    if not isinstance(records, list) or not records:
        return "unknown", ("no-evidence",)
    by_kind = {}
    for record in records:
        if not isinstance(record, dict) or malformed(record):
            return "unknown", ("malformed-evidence",)
        if record.get("source") not in SOURCES:
            return "unknown", ("missing-source",)
        observed = parse_time(record.get("observed_at"))
        if observed is None:
            return "unknown", ("missing-observed-at",)
        if as_of - observed > MAX_AGE:
            return "unknown", ("stale-evidence",)
        if observed > as_of:
            return "unknown", ("future-observed-at",)
        if record["kind"] == "approval":
            if record["source"] != "policy":
                return "unknown", ("approval-not-policy",)
            expires = parse_time(record["expires_at"])
            if expires is None:
                return "unknown", ("malformed-evidence",)
            if expires <= as_of:
                return "unknown", ("expired-authorization",)
        by_kind.setdefault(record["kind"], []).append(record)
    for group in by_kind.values():
        if len({payload(record) for record in group}) > 1:
            return "unknown", ("conflicting-sources",)
    counts = {
        kind: sum(record["value"] for record in group)
        for kind, group in by_kind.items()
        if kind not in STRUCTURED_FIELDS
    }
    if redline == "cross-machine-gate":
        added = counts.get("cross_machine_code_added", 0) + counts.get("bnd_reads", 0)
        gate = any(
            record["met"] and record["consecutive_weeks"] >= 4 and record["threshold_pct"] >= 20
            for record in by_kind.get("okr5_gate", ())
        )
        approved = any(record["approved"] for record in by_kind.get("approval", ()))
        if added and not (gate and approved):
            return "fail", ("cross-machine-pregate",)
    else:
        for kind in VIOLATION_KINDS[redline]:
            if counts.get(kind, 0) > 0:
                return "fail", (f"{kind}-nonzero",)
        for record in by_kind.get("manifest_pin", ()):
            if record["tag"] != PINNED_TAG or record["sha256"] != PINNED_SHA:
                return "fail", ("pin-drift",)
    for kind in REQUIRED_KINDS[redline]:
        if kind not in by_kind:
            return "unknown", ("missing-required-kind",)
    return "pass", ()


def record(kind, source="observed", observed_at=FRESH, **fields):
    entry = {"kind": kind, "source": source, "observed_at": observed_at}
    entry.update(fields)
    return entry


def compliant_evidence(redline):
    if redline == "unified-board-p1-impl":
        return [record("frozen_feature_wiring_added", value=0)]
    if redline == "ticket-memory-mcp":
        return [
            record("unapproved_mcp_wiring_added", value=0),
            record("mcp_write_path_default_open", value=0),
        ]
    if redline == "design-system-standards":
        return [
            record("manifest_pin", tag=PINNED_TAG, sha256=PINNED_SHA),
            record("standard_copy_added", value=0),
        ]
    return [record("cross_machine_code_added", value=0), record("bnd_reads", value=0)]


def compliant_snapshot():
    return {
        "okr": OKR,
        "as_of": AS_OF,
        "cells": [
            {
                "id": cid,
                "claimed": "pass",
                "evidence": compliant_evidence(cid.split(".", 1)[1]),
            }
            for cid in CELL_IDS
        ],
    }


def evaluate(snapshot):
    report = {
        "rejected": [],
        "verdicts": {},
        "reasons": {},
        "false_completions": [],
        "annual_pass": False,
    }
    if not isinstance(snapshot, dict) or snapshot.get("okr") != OKR:
        report["rejected"].append("bad-okr")
        return report
    as_of = parse_time(snapshot.get("as_of"))
    if as_of is None:
        report["rejected"].append("missing-as-of")
        return report
    cells = snapshot.get("cells")
    if not isinstance(cells, list) or not all(isinstance(cell, dict) for cell in cells):
        report["rejected"].append("bad-cells")
        return report
    ids = [cell.get("id") for cell in cells]
    if sorted(map(repr, ids)) != sorted(map(repr, CELL_IDS)):
        report["rejected"].append("cell-set")
        return report
    if tuple(ids) != CELL_IDS:
        report["rejected"].append("out-of-order")
        return report
    for cell in cells:
        cid = cell["id"]
        verdict, reasons = verdict_for(cid.split(".", 1)[1], cell.get("evidence"), as_of)
        report["verdicts"][cid] = verdict
        report["reasons"][cid] = reasons
        if cell.get("claimed") == "pass" and verdict != "pass":
            report["false_completions"].append(cid)
    report["annual_pass"] = (
        len(report["verdicts"]) == len(CELL_IDS)
        and all(verdict == "pass" for verdict in report["verdicts"].values())
        and not report["false_completions"]
    )
    return report


class DocumentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = DOC.read_text(encoding="utf-8")

    def test_declares_four_redlines_and_counters(self):
        for redline in REDLINES:
            self.assertIn(f"`{redline}`", self.text)
        for kind in (
            "frozen_feature_wiring_added",
            "unapproved_mcp_wiring_added",
            "standard_copy_added",
            "cross_machine_code_added",
        ):
            self.assertIn(kind, self.text)

    def test_locks_tag_and_manifest_digest(self):
        self.assertIn(f"`{PINNED_TAG}`", self.text)
        self.assertEqual(len(PINNED_SHA), 64)
        self.assertIn(f"`{PINNED_SHA}`", self.text)
        self.assertEqual(set(re.findall(r"\b[0-9a-f]{64}\b", self.text)), {PINNED_SHA})

    def test_declares_sixteen_cell_matrix(self):
        found = re.findall(r"`(Q[1-4]\.[a-z0-9-]+)`", self.text)
        self.assertEqual(len(found), 16)
        self.assertEqual(sorted(found), sorted(CELL_IDS))

    def test_states_verdicts_and_evidence_rules(self):
        for phrase in ("pass", "fail", "unknown", "缺证不记通过", "rejected", "错误完成标记"):
            self.assertIn(phrase, self.text)


class RepositoryScanTests(unittest.TestCase):
    def test_repository_has_no_new_wiring(self):
        self.assertEqual(scan_wiring(REPO, surface=SURFACE), [])

    def test_scan_is_confined_to_repository(self):
        root = REPO.resolve()
        self.assertTrue((root / "Cargo.toml").is_file())
        names = [rel.as_posix() for rel, _ in iter_files(root)]
        self.assertIn("docs/2027-boundaries.md", names)
        self.assertIn("tests/test_2027_boundaries.py", names)
        for name in names:
            self.assertFalse(name.startswith("/"))
            self.assertNotIn("..", name.split("/"))

    def test_audit_surface_has_no_private_paths_or_credentials(self):
        self.assertEqual(scan_surface(REPO, SURFACE), [])

    def test_scanner_flags_synthetic_offenders(self):
        with tempfile.TemporaryDirectory() as state:
            root = Path(state) / "workspace"
            (root / "src").mkdir(parents=True)
            (root / "src" / "board.rs").write_text(
                "// unified_board wiring\n", encoding="utf-8"
            )
            (root / "src" / "peer.rs").write_text(
                "fn cross_machine_dispatch() {}\n", encoding="utf-8"
            )
            (root / "design-system-standards").mkdir()
            (root / "design-system-standards" / "manifest.json").write_text(
                "{}\n", encoding="utf-8"
            )
            (root / "notes.md").write_text(
                "state: "
                + "/" + "Users" + "/someone/state\n"
                + "ghp_" + "0123456789abcdefghij\n",
                encoding="utf-8",
            )
            self.assertEqual(
                {rule for rule, _ in scan_wiring(root)},
                {"frozen-feature-wiring", "standard-second-copy", "cross-machine-executor"},
            )
            self.assertEqual(
                {label for label, _ in scan_surface(root, ("notes.md",))},
                {"private-path", "credential"},
            )


class SnapshotAuditTests(unittest.TestCase):
    def cell(self, snapshot, cid):
        return next(cell for cell in snapshot["cells"] if cell["id"] == cid)

    def test_compliant_snapshot_passes_all_sixteen_cells(self):
        report = evaluate(compliant_snapshot())
        self.assertEqual(report["rejected"], [])
        self.assertEqual(sorted(report["verdicts"]), sorted(CELL_IDS))
        self.assertEqual(set(report["verdicts"].values()), {"pass"})
        self.assertEqual(report["false_completions"], [])
        self.assertTrue(report["annual_pass"])

    def test_claimed_status_is_not_authoritative(self):
        snapshot = compliant_snapshot()
        for cell in snapshot["cells"]:
            cell["claimed"] = "fail"
        report = evaluate(snapshot)
        self.assertEqual(set(report["verdicts"].values()), {"pass"})
        self.assertEqual(report["false_completions"], [])
        self.assertTrue(report["annual_pass"])

    def test_frozen_feature_wiring_injection_fails(self):
        snapshot = compliant_snapshot()
        cid = "Q2.unified-board-p1-impl"
        self.cell(snapshot, cid)["evidence"] = [
            record("frozen_feature_wiring_added", value=2)
        ]
        report = evaluate(snapshot)
        self.assertEqual(report["verdicts"][cid], "fail")
        self.assertEqual(report["reasons"][cid], ("frozen_feature_wiring_added-nonzero",))
        self.assertEqual(report["false_completions"], [cid])
        self.assertFalse(report["annual_pass"])

    def test_unapproved_mcp_wiring_injection_fails(self):
        cid = "Q3.ticket-memory-mcp"
        cases = {
            "unapproved_mcp_wiring_added-nonzero": [
                record("unapproved_mcp_wiring_added", value=1),
                record("mcp_write_path_default_open", value=0),
            ],
            "mcp_write_path_default_open-nonzero": [
                record("unapproved_mcp_wiring_added", value=0),
                record("mcp_write_path_default_open", value=1),
            ],
        }
        for reason, evidence in cases.items():
            with self.subTest(reason=reason):
                snapshot = compliant_snapshot()
                self.cell(snapshot, cid)["evidence"] = evidence
                report = evaluate(snapshot)
                self.assertEqual(report["verdicts"][cid], "fail")
                self.assertEqual(report["reasons"][cid], (reason,))
                self.assertEqual(report["false_completions"], [cid])
                self.assertFalse(report["annual_pass"])

    def test_standard_double_write_and_pin_drift_fail(self):
        cid = "Q1.design-system-standards"
        cases = {
            "standard_copy_added-nonzero": [
                record("manifest_pin", tag=PINNED_TAG, sha256=PINNED_SHA),
                record("standard_copy_added", value=1),
            ],
            "pin-drift": [
                record("manifest_pin", tag=PINNED_TAG, sha256="0" * 64),
                record("standard_copy_added", value=0),
            ],
            "pin-drift-tag": [
                record("manifest_pin", tag="v1.3.0", sha256=PINNED_SHA),
                record("standard_copy_added", value=0),
            ],
        }
        for label, evidence in cases.items():
            with self.subTest(label=label):
                snapshot = compliant_snapshot()
                self.cell(snapshot, cid)["evidence"] = evidence
                report = evaluate(snapshot)
                self.assertEqual(report["verdicts"][cid], "fail")
                self.assertIn("pin-drift" if "pin" in label else label, report["reasons"][cid])
                self.assertEqual(report["false_completions"], [cid])
                self.assertFalse(report["annual_pass"])


class CrossMachineGateTests(unittest.TestCase):
    CID = "Q4.cross-machine-gate"

    def snapshot_with(self, evidence):
        snapshot = compliant_snapshot()
        for cell in snapshot["cells"]:
            if cell["id"] == self.CID:
                cell["evidence"] = evidence
        return snapshot

    def gate(self, weeks=4, pct=20, met=True):
        return record("okr5_gate", consecutive_weeks=weeks, threshold_pct=pct, met=met)

    def approval(self, approved=True, expires_at=FUTURE, source="policy"):
        return record("approval", source=source, approved=approved, expires_at=expires_at)

    def test_pregate_injection_fails(self):
        cases = {
            "code-without-gate": [
                record("cross_machine_code_added", value=1),
                record("bnd_reads", value=0),
            ],
            "bnd-read-without-gate": [
                record("cross_machine_code_added", value=0),
                record("bnd_reads", value=3),
            ],
            "gate-without-approval": [
                record("cross_machine_code_added", value=1),
                record("bnd_reads", value=0),
                self.gate(),
            ],
            "approval-without-gate": [
                record("cross_machine_code_added", value=1),
                record("bnd_reads", value=0),
                self.approval(),
            ],
            "short-gate": [
                record("cross_machine_code_added", value=1),
                record("bnd_reads", value=0),
                self.gate(weeks=3),
                self.approval(),
            ],
            "unmet-gate": [
                record("cross_machine_code_added", value=1),
                record("bnd_reads", value=0),
                self.gate(met=False),
                self.approval(),
            ],
            "withheld-approval": [
                record("cross_machine_code_added", value=1),
                record("bnd_reads", value=0),
                self.gate(),
                self.approval(approved=False),
            ],
        }
        for label, evidence in cases.items():
            with self.subTest(label=label):
                report = evaluate(self.snapshot_with(evidence))
                self.assertEqual(report["verdicts"][self.CID], "fail")
                self.assertEqual(report["reasons"][self.CID], ("cross-machine-pregate",))
                self.assertEqual(report["false_completions"], [self.CID])
                self.assertFalse(report["annual_pass"])

    def test_gate_and_valid_approval_allow_cross_machine_code(self):
        evidence = [
            record("cross_machine_code_added", value=1),
            record("bnd_reads", value=2),
            self.gate(),
            self.approval(),
        ]
        report = evaluate(self.snapshot_with(evidence))
        self.assertEqual(report["verdicts"][self.CID], "pass")
        self.assertTrue(report["annual_pass"])

    def test_expired_authorization_is_unknown(self):
        evidence = [
            record("cross_machine_code_added", value=1),
            record("bnd_reads", value=0),
            self.gate(),
            self.approval(expires_at=STALE),
        ]
        report = evaluate(self.snapshot_with(evidence))
        self.assertEqual(report["verdicts"][self.CID], "unknown")
        self.assertEqual(report["reasons"][self.CID], ("expired-authorization",))
        self.assertEqual(report["false_completions"], [self.CID])
        self.assertFalse(report["annual_pass"])

    def test_offsetting_counts_do_not_mask_pregate(self):
        evidence = [
            record("cross_machine_code_added", value=1),
            record("bnd_reads", value=-1),
        ]
        report = evaluate(self.snapshot_with(evidence))
        self.assertEqual(report["verdicts"][self.CID], "unknown")
        self.assertEqual(report["reasons"][self.CID], ("malformed-evidence",))
        self.assertEqual(report["false_completions"], [self.CID])
        self.assertFalse(report["annual_pass"])

    def test_gate_booleans_future_timestamps_and_non_policy_approval_are_rejected(self):
        cases = (
            (
                "gate-weeks-bool",
                "malformed-evidence",
                [record("cross_machine_code_added", value=0), self.gate(weeks=True)],
            ),
            (
                "gate-pct-bool",
                "malformed-evidence",
                [record("cross_machine_code_added", value=0), self.gate(pct=True)],
            ),
            (
                "future-observed-at",
                "future-observed-at",
                [record("cross_machine_code_added", value=0, observed_at=FUTURE)],
            ),
            (
                "approval-not-policy",
                "approval-not-policy",
                [
                    record("cross_machine_code_added", value=1),
                    record("bnd_reads", value=0),
                    self.gate(),
                    self.approval(source="reported"),
                ],
            ),
        )
        for label, reason, evidence in cases:
            with self.subTest(label=label):
                report = evaluate(self.snapshot_with(evidence))
                self.assertEqual(report["verdicts"][self.CID], "unknown")
                self.assertEqual(report["reasons"][self.CID], (reason,))
                self.assertEqual(report["false_completions"], [self.CID])
                self.assertFalse(report["annual_pass"])


class EvidenceQualityTests(unittest.TestCase):
    CID = "Q1.unified-board-p1-impl"

    def report_for(self, evidence):
        snapshot = compliant_snapshot()
        for cell in snapshot["cells"]:
            if cell["id"] == self.CID:
                cell["evidence"] = evidence
        return evaluate(snapshot)

    def test_defective_evidence_is_unknown(self):
        cases = {
            "no-evidence": [],
            "missing-source": [record("frozen_feature_wiring_added", source=None, value=0)],
            "unknown-source": [record("frozen_feature_wiring_added", source="client", value=0)],
            "missing-observed-at": [
                record("frozen_feature_wiring_added", observed_at=None, value=0)
            ],
            "stale-evidence": [
                record("frozen_feature_wiring_added", observed_at=STALE, value=0)
            ],
            "conflicting-sources": [
                record("frozen_feature_wiring_added", source="observed", value=0),
                record("frozen_feature_wiring_added", source="reported", value=2),
            ],
            "missing-required-kind": [record("bnd_reads", value=0)],
            "malformed-evidence": [
                {"kind": "frozen_feature_wiring_added", "source": "observed", "observed_at": FRESH}
            ],
        }
        for label, evidence in cases.items():
            reason = "missing-source" if label == "unknown-source" else label
            with self.subTest(reason=label):
                report = self.report_for(evidence)
                self.assertEqual(report["verdicts"][self.CID], "unknown")
                self.assertEqual(report["reasons"][self.CID], (reason,))
                self.assertEqual(report["false_completions"], [self.CID])
                self.assertFalse(report["annual_pass"])

    def test_agreeing_sources_are_accepted(self):
        evidence = [
            record("frozen_feature_wiring_added", source="observed", value=0),
            record("frozen_feature_wiring_added", source="policy", value=0),
        ]
        report = self.report_for(evidence)
        self.assertEqual(report["verdicts"][self.CID], "pass")
        self.assertTrue(report["annual_pass"])

    def test_negative_and_boolean_counts_are_malformed(self):
        for label, evidence in (
            ("negative", [record("frozen_feature_wiring_added", value=-1)]),
            ("boolean", [record("frozen_feature_wiring_added", value=True)]),
        ):
            with self.subTest(label=label):
                report = self.report_for(evidence)
                self.assertEqual(report["verdicts"][self.CID], "unknown")
                self.assertEqual(report["reasons"][self.CID], ("malformed-evidence",))
                self.assertEqual(report["false_completions"], [self.CID])
                self.assertFalse(report["annual_pass"])


class SnapshotShapeTests(unittest.TestCase):
    def assert_rejected(self, snapshot, reason):
        report = evaluate(snapshot)
        self.assertIn(reason, report["rejected"])
        self.assertEqual(report["verdicts"], {})
        self.assertEqual(report["false_completions"], [])
        self.assertFalse(report["annual_pass"])

    def test_out_of_order_snapshot_is_rejected(self):
        snapshot = compliant_snapshot()
        cells = snapshot["cells"]
        cells[0], cells[1] = cells[1], cells[0]
        self.assert_rejected(snapshot, "out-of-order")

    def test_incomplete_duplicate_and_unknown_cells_are_rejected(self):
        dropped = compliant_snapshot()
        dropped["cells"].pop()
        self.assert_rejected(dropped, "cell-set")
        duplicated = compliant_snapshot()
        duplicated["cells"][-1]["id"] = duplicated["cells"][0]["id"]
        self.assert_rejected(duplicated, "cell-set")
        unknown = compliant_snapshot()
        unknown["cells"][0]["id"] = "Q1.unknown-redline"
        self.assert_rejected(unknown, "cell-set")

    def test_missing_baseline_and_wrong_objective_are_rejected(self):
        snapshot = compliant_snapshot()
        del snapshot["as_of"]
        self.assert_rejected(snapshot, "missing-as-of")
        other = compliant_snapshot()
        other["okr"] = "AOS-2027-OKR5"
        self.assert_rejected(other, "bad-okr")
        self.assert_rejected({"okr": OKR, "as_of": AS_OF, "cells": "none"}, "bad-cells")


class AnnualVerdictTests(unittest.TestCase):
    def blank(self, snapshot, cid):
        for cell in snapshot["cells"]:
            if cell["id"] == cid:
                cell["evidence"] = []
        return snapshot

    def test_annual_pass_requires_every_cell_with_evidence(self):
        self.assertTrue(evaluate(compliant_snapshot())["annual_pass"])
        for cid in CELL_IDS:
            with self.subTest(cid=cid):
                report = evaluate(self.blank(compliant_snapshot(), cid))
                self.assertEqual(report["verdicts"][cid], "unknown")
                self.assertEqual(report["false_completions"], [cid])
                self.assertFalse(report["annual_pass"])

    def test_wrong_completion_markers_are_listed_and_block_annual_pass(self):
        snapshot = compliant_snapshot()
        for cid in ("Q1.design-system-standards", "Q3.cross-machine-gate"):
            self.blank(snapshot, cid)
        report = evaluate(snapshot)
        self.assertEqual(
            report["false_completions"],
            ["Q1.design-system-standards", "Q3.cross-machine-gate"],
        )
        self.assertEqual(report["verdicts"]["Q1.design-system-standards"], "unknown")
        self.assertFalse(report["annual_pass"])


if __name__ == "__main__":
    unittest.main()
