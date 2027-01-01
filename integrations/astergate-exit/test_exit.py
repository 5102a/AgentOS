import json
from pathlib import Path
import tempfile
import unittest

import decisions
import exit_gate as gate


def encoded(doc):
    return json.dumps(doc).encode()


class ExitTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        root = Path(work.name).resolve()
        self.target = root / "check"
        self.backup = root / "original"
        self.old, self.new = b"original", b"replacement"
        self.target.write_bytes(self.old)
        self.target.chmod(0o700)
        self.calls = []
        self.inventory = {"images": "disabled-restorable", "decisions": "included",
                          "text": "offline"}

    def invoke(self, action, check=None):
        def allow(phase):
            self.calls.append(phase)
            return True

        gate.health(action, self.target, self.backup, gate.digest(self.old),
                    self.new, check or allow)

    def test_reversible(self):
        self.invoke("inspect")
        self.assertFalse(self.backup.exists())
        self.invoke("prepare")
        self.assertEqual(self.target.read_bytes(), self.old)
        with self.assertRaises(FileExistsError):
            self.invoke("prepare")
        self.invoke("apply")
        self.assertEqual(self.target.read_bytes(), self.new)
        self.invoke("restore")
        self.assertEqual(self.target.read_bytes(), self.old)
        self.assertEqual(self.backup.read_bytes(), self.old)
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.calls, ["before", "before", "after"])

    def test_fail_closed(self):
        deny = lambda _: gate.require(False, "no permit")
        for missing in (None, False, 1):
            with self.assertRaises(gate.Blocked):
                self.invoke("prepare", lambda _: missing)
        with self.assertRaises(gate.Blocked):
            self.invoke("prepare", deny)
        with self.assertRaises(FileNotFoundError):
            self.invoke("apply")
        self.invoke("prepare")
        with self.assertRaises(gate.Blocked):
            self.invoke("apply", deny)
        self.assertEqual(self.target.read_bytes(), self.old)
        self.backup.write_bytes(b"drift")
        with self.assertRaises(gate.Blocked):
            self.invoke("apply")
        self.backup.unlink()
        self.backup.symlink_to(self.target)
        with self.assertRaises(gate.Blocked):
            self.invoke("apply")

    def test_external_change(self):
        self.invoke("prepare")
        with self.assertRaises(gate.Blocked):
            self.invoke("apply", lambda _: self.target.write_bytes(b"other") == 5)
        self.assertEqual(self.target.read_bytes(), b"other")
        with self.assertRaises(gate.Blocked):
            self.invoke("restore")

    def test_sockets(self):
        shared = "p1\ncstore\nf1\nn127.0.0.1:12000\nTST=LISTEN\n"
        running = shared + "p2\ncapi\nf4\nn127.0.0.1:12001\nTST=LISTEN\n"
        scope = ({12001: "api"}, {12000})
        gate.sockets(running, "before", *scope)
        gate.sockets(shared, "after", *scope)
        for sample, phase in [
            ("", "after"), (running, "after"), (shared, "before"),
            (running.replace("capi", "cother"), "before"),
            (running.replace("127.0.0.1", "0.0.0.0"), "before"),
            (running + "TQR=1\n", "before"), (shared + "p3\ncother\nf4\n", "after"),
            (running + "f3\nn127.0.0.1:12001->127.0.0.1:15000\nTST=ESTABLISHED", "before"),
            (shared + "f3\nn127.0.0.1:12001", "after"),
        ]:
            with self.assertRaises(gate.Blocked):
                gate.sockets(sample, phase, *scope)

    def test_evidence(self):
        change = "a" * 64
        for phase in ("before", "after"):
            flags = gate.CHECKS | {"dormancy_approved", "no_active_consumers",
                                  "mappings_preserved", "new_requests_blocked"}
            if phase == "after":
                flags |= {"supervisor_disabled", "processes_exited"}
            doc = dict(change=change, observed=100, phase=phase,
                       consumers=self.inventory, checks=dict.fromkeys(flags, True),
                       counts=dict.fromkeys(gate.COUNTS, 0))

            def check(raw):
                gate.evidence(raw, phase, change, self.inventory, 110)

            check(encoded(doc))
            with self.assertRaises(gate.Blocked):
                check(b'{"observed":100,' + encoded(doc)[1:])
            for field, value in [("observed", 49), ("observed", 111), ("unknown", 0),
                                 ("change", "b" * 64), ("consumers", {}), ("phase", "")]:
                with self.assertRaises(gate.Blocked):
                    check(encoded(doc | {field: value}))
            for section, bad in (("checks", [False, 1]), ("counts", [1, False, 0.0])):
                for key in doc[section]:
                    for value in bad:
                        with self.assertRaises(gate.Blocked):
                            check(encoded(doc | {section: doc[section] | {key: value}}))


class DecisionTests(unittest.TestCase):
    def setUp(self):
        self.req = {"model": "demo", "state": [], "questions": {
            "rating": {"type": "noul"},
            "route": {"type": "choice", "criteria": {"one": "A", "wait": "B"}}}}
        self.reply = {"model": "demo", "answers": {
            "rating": {"noul": 0.5},
            "route": {"type": "choice", "choice": "wait",
                      "probabilities": {"one": 0.25, "wait": 0.75}}}}

    def test_aliases(self):
        for path in ("/v1/decisions", "/v1/systemone"):
            raw = encoded(self.req)
            self.assertEqual(decisions.map_request(path, raw, "demo"), ("/decisions", raw))
            self.assertEqual(decisions.validate_reply(path, raw, "demo", 200,
                                                       encoded(self.reply)), self.reply["answers"])
            with_usage = self.reply | {"id": "sample", "usage": {"total_tokens": 4}}
            self.assertEqual(decisions.validate_reply(path, raw, "demo", 200,
                                                       encoded(with_usage)), self.reply["answers"])

    def test_denied(self):
        path = "/v1/decisions"
        for change in ({"stream": True}, {"provider": {}}, {"model": "other"},
                       {"questions": {}}, {"state": None}):
            with self.assertRaises(gate.Blocked):
                decisions.map_request(path, encoded(self.req | change), "demo")
        with self.assertRaises(gate.Blocked):
            decisions.map_request("/v1/chat/completions", encoded(self.req), "demo")
        for status, reply in [(429, self.reply), (200, self.reply | {"model": "other"}),
                              (200, {"model": "demo", "answers": {}})]:
            with self.assertRaises(gate.Blocked):
                decisions.validate_reply(path, encoded(self.req), "demo", status, encoded(reply))
        for key, bad in [("route", {"choice": "one"}), ("route", {"probabilities": {}}),
                         ("rating", {"noul": True}), ("rating", {"noul": 2})]:
            answers = self.reply["answers"].copy()
            answers[key] = answers[key] | bad
            with self.assertRaises(gate.Blocked):
                decisions.validate_reply(path, encoded(self.req), "demo", 200,
                                         encoded(self.reply | {"answers": answers}))

    def test_refusal_wins_even_with_valid_answers(self):
        # Every case contains a valid answer for every question.
        for path in ("/v1/decisions", "/v1/systemone"):
            for marker in ({"refusal": "declined"}, {"error": {"code": "denied"}},
                           {"finish_reason": "content_filter"}, {"blocked": True},
                           {"status": "refused"}, {"usage": {"error": "declined"}},
                           {"usage": {"total_tokens": 1, "refused": True}}):
                with self.subTest(path=path, marker=marker), self.assertRaises(gate.Blocked):
                    decisions.validate_reply(path, encoded(self.req), "demo", 200,
                                             encoded(self.reply | marker))
            for name in ("rating", "route"):
                answers = self.reply["answers"].copy()
                answers[name] = answers[name] | {"refusal": "declined"}
                with self.subTest(path=path, name=name), self.assertRaises(gate.Blocked):
                    decisions.validate_reply(path, encoded(self.req), "demo", 200,
                                             encoded(self.reply | {"answers": answers}))

    def test_tied_winners_are_ambiguous(self):
        route = self.reply["answers"]["route"]
        route["probabilities"] = {"one": 0.5, "wait": 0.5}
        for path in ("/v1/decisions", "/v1/systemone"):
            for choice in route["probabilities"]:
                route["choice"] = choice
                with self.subTest(path=path, choice=choice), self.assertRaises(gate.Blocked):
                    decisions.validate_reply(path, encoded(self.req), "demo", 200,
                                             encoded(self.reply))


if __name__ == "__main__":
    unittest.main()
