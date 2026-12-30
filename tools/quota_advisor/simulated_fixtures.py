"""Synthetic authenticated projections and an independently counted fake upstream.

No adapter in main imports this module. All identities and times are synthetic.
"""

from collections import Counter
from dataclasses import asdict
from pathlib import Path
import tempfile
import unittest

from consumer_policy import Offer, Request
from fleet import GO as GO, SLOTS, catalog
from fleet_proofs import enrollment
from jury import VENDORS
from receipts import UNLIMITED
from reservations import Store
from unlimited_verifier import DURATION

NOW = 1800000000
D, Z, M = UNLIMITED
F = "deepseek-v4.1-flash"
CDX, GEM, CL = "gpt-6.3-astra", "gemini-4-neon", "claude-opus-5.6"
SHA = "c" * 40


def sample(pool, week="90", short="90", at=NOW):
    return dict(
        pool=pool,
        epoch=1,
        at=at,
        source="subscription",
        blocked=False,
        applicable=dict(week="metered", short="metered"),
        windows=dict(
            week=dict(left=week, reset=at + 60000, seq=1),
            short=dict(left=short, reset=at + 6000, seq=1),
        ),
    )


def evidence(pin, at=NOW):
    slot = pin["slot"]
    kind = "ultra_unlimited" if slot == "omp" else "go_standard"
    common = dict(pin=pin, at=at, expires=at + 300)
    request = slot + "-" + pin["model"]
    return dict(
        I=dict(common, revoked=False),
        E=dict(
            common,
            start=at - 1000,
            end=at - 1000 + DURATION,
            active=True,
            covered=True,
            funding="coding_plan",
            kind=kind,
            guard_version=2,
            overage_allowed=False,
            paid_fallback=False,
            active_wallet_use=False,
            recharge_usd=0.0,
            balanceUsd=0.0,
            apiWalletEnabled=False,
            overage_blocked=True,
            wallet_charge_blocked=True,
            enforcement_scope="per_request",
        ),
        R=dict(
            common,
            targets=[pin.copy()],
            max_attempts=1,
            retry_enabled=False,
            model_fallback=False,
            fallback_on=[],
            channel=dict(
                max_attempts=1,
                fallback_on=[],
                retry=dict(enabled=False, maxRetries=0),
                modelFallback=False,
            ),
        ),
        S=dict(
            common,
            request=request,
            invoice_request=request,
            response_model=pin["model"],
            complete=True,
            egress=1,
            wallet=0,
            extra=0,
            gift=0,
            plan=kind,
            units=1,
            invoice_units=1,
        ),
    )


def offer(model, client, pool, slot="", parents=(), scores=(80,) * 6):
    return Offer(
        model,
        client,
        pool,
        VENDORS[model],
        "high",
        "astergate-local/anthropic-compat/" + model if slot else model,
        parents,
        scores,
        {p: dict(week="0.01", short="0.01") for p in (pool, *parents)},
        slot,
    )


def od(slot="omp", model=D):
    return offer(model, "omp", slot, slot)


class FakeUpstream:
    def __init__(self):
        self.calls = Counter()
        self.by_pool = Counter()
        self.receipts = {}

    def execute(self, intent, watermarks):
        key = intent["dedup_key"]
        self.calls[key] += 1
        self.by_pool[key, intent["target"]["pool"]] += 1
        self.receipts[key, intent["generation"]] = dict(
            intent,
            execution_mode="simulated",
            complete=True,
            accepted=True,
            status=200,
            failure=None,
            response_model=intent["target"]["model"],
            result="completed-" + intent["checkpoint_ref"],
            paid=0,
            wallet=False,
            extra=False,
            watermarks=watermarks,
        )


class Host:
    def __init__(self, at=None):
        if at is None:
            at = NOW
        self.at = at
        self.slots = {
            s: dict(
                slot=s,
                workspace="space-" + s,
                member="member-" + s,
                account="acct-" + s,
                gateway=s,
                method="independent",
                generation="g1",
                pool=s,
                policy="p1",
                endpoint="https://fixture.invalid/v1/messages",
                bindings={m: od(s, m).binding for m in catalog(s)},
            )
            for s in SLOTS
        }
        self.proofs = {
            (s, m): evidence(enrollment(self.slots, s, m), at)
            for s in SLOTS
            for m in catalog(s)
        }
        self.usage = {
            p: sample(p, at=at)
            for p in (*SLOTS, "codex", "agy", "claude", "third", "parent")
        }
        self.options = [
            offer(CDX, "codex", "codex"),
            offer(GEM, "agy", "agy"),
            offer(CL, "claude", "claude"),
            od(),
        ]
        self.jobs = {}
        self.overrides = {}
        self.author_receipts = [
            dict(vendor="openai", model=CDX, complete=True, sha=SHA)
        ]
        self.safe = True
        self.stopped = True
        self.drift = {}
        self.upstream = FakeUpstream()

    def task(self, key="step", **options):
        req = Request(
            **(
                dict(
                    key=key,
                    consumer_role="bot",
                    priority="P1",
                    level="L3",
                    session="session-" + key,
                    strong=False,
                    frozen_sha=SHA,
                )
                | options
            )
        )
        self.jobs[key] = req
        return req

    def request(self, key):
        return self.jobs.get(key)

    def authors(self, req):
        return self.author_receipts

    def roster(self):
        return self.slots

    def read(self, slot, model):
        return self.proofs[slot, model]

    def samples(self):
        return self.usage

    def offers(self, req):
        return self.options

    def grant(self, req, o):
        return dict(
            request=asdict(req),
            target=o.target(req),
            binding=o.binding,
            session=req.session,
            slot=o.slot,
            parents=o.parents,
            at=self.at,
            expires=self.at + 600,
            healthy=True,
            allowed=True,
            generation="g1",
            kind="subscription"
            if not o.slot
            else "ultra_unlimited"
            if o.slot == "omp"
            else "go_standard",
            extra_credits=False,
            overage=False,
            paid_fallback=False,
            useG1Credits=False,
            retry=False,
            api_wallet=False,
            isolated=True,
            epochs={p: 1 for p in (o.pool, *o.parents)},
        ) | self.overrides.get(o.pool, {})

    def inspect(self, req, phase, proposed):
        return proposed | self.drift.get(phase, {}), self.safe

    def stopped_without_effect(self, key, gen):
        return self.stopped

    def count(self, key):
        return self.upstream.calls[key]

    def receipt(self, key, gen):
        return self.upstream.receipts[key, gen]

    def exhaust(self, *pools, window="week"):
        for p in pools:
            self.usage[p]["windows"][window].update(
                left="0", seq=self.usage[p]["windows"][window]["seq"] + 1
            )

    def restore(self, pool, window="week"):
        w = self.usage[pool]["windows"][window]
        w.update(left="90", seq=w["seq"] + 1)


class Simulated(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        state = root / "state"
        state.mkdir(mode=0o700)
        self.store = Store(state)
        self.store.initialize()
        self.host = Host()

    def data(self):
        with self.store.transaction(readonly=True) as data:
            return data
