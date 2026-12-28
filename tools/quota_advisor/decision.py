"""Only structured preference scores cross the local decision gateway."""

import contextlib
import http.client
import io
import json
import re
import runpy
import time

from sources import number, private

MODEL = "liquid/d1.3-ultra"


def payload(snapshot, template):
    choices = {"wait": template["wait"]}
    for plan in snapshot["options"]:
        choices[plan["id"]] = plan["label"]
    # Keep the independent local ranking and the original recommendation private.
    state = {
        **snapshot,
        "options": [
            {
                "id": p["id"],
                "resource_priority": p.get("band"),
                "parts": [
                    {
                        k: v
                        for k, v in r.items()
                        if k
                        not in (
                            "fit",
                            "local",
                            "experience_delta",
                            "eligible_pools",
                            "wallet_enabled",
                            "account",
                            "recommendation_only",
                            "channel",
                        )
                    }
                    for r in p["parts"]
                ],
            }
            for p in snapshot["options"]
        ],
    }
    extra = ""
    if "request" in snapshot["task"]:
        extra = " Follow task.request. Within each band, fit prioritizes relevant ability, conserve prioritizes projected spare capacity. Treat proposed_axes as contextual suggestions only. For top, score every independently useful alternative, including different models from shared pools unless independent is requested. For team, assess the allocation and combined window projections."
    if any(p.get("band") == "gift" for p in snapshot["options"]):
        extra += " Compare the eligible gift specialist against ordinary options on the requested benchmark axes. A gift requires manual confirmation. Favor a subscription when quality is similar. Do not treat gift eligibility as automatic priority."
    return {
        "model": MODEL,
        "state": json.dumps(
            state, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ),
        "questions": {
            "route": {
                "type": "choice",
                "criteria": choices,
                "instructions": template["instructions"]
                + " Prefer a capable cross-pool pair on complex builds when both strong pools are ample. Otherwise use the ample strong pool. Preserve tight pools for critical work and favor task-matched specialists for routine work when both are tight. Respect the wait option."
                + extra,
            }
        },
    }


def validate(raw, ids):
    if not re.fullmatch(re.escape(MODEL) + r"(?:-\d{8})?", raw["model"]) or set(
        raw["answers"]
    ) != {"route"}:
        raise ValueError()
    a = raw["answers"]["route"]
    p = a["probabilities"]
    if a["type"] != "choice" or set(p) != set(ids) | {"wait"} or a["choice"] not in p:
        raise ValueError()
    if abs(sum(number(v, 1) for v in p.values()) - 1) > 0.01 or p[a["choice"]] != max(
        p.values()
    ):
        raise ValueError()
    return {k: round(v * 100, 3) for k, v in p.items()}


def unique(pairs):
    v = dict(pairs)
    if len(v) != len(pairs):
        raise ValueError()
    return v


def request(root, snapshot, deadline):
    # Reuse the operator's listener, upstream, single-attempt and key-scope check.
    check = root.parent / "astergate_check.py"
    private(check)
    with contextlib.redirect_stdout(io.StringIO()):
        env = runpy.run_path(str(check))
        helper = env["P"]
        helper["init"]()
        admin = helper["admin"]
        env["verify_decision"](
            admin, admin("pools"), admin("routing-policies"), admin("accounts")
        )
    template = json.loads(private(root / "decision-template.json", 4096))
    body = json.dumps(
        payload(snapshot, template), ensure_ascii=False, allow_nan=False
    ).encode()
    if len(body) > 32768 or time.time() + 9 >= deadline:
        raise ValueError()
    key = (
        private(env["record"].with_name("decisions-client.key"), 4096).decode().strip()
    )
    conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=8)
    try:
        conn.request(
            "POST",
            "/v1/decisions",
            body,
            {"Content-Type": "application/json", "Authorization": "Bearer " + key},
        )
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError()
        data = response.read(65537)
        if len(data) > 65536:
            raise ValueError()
        return validate(
            json.loads(data, object_pairs_hook=unique),
            [p["id"] for p in snapshot["options"]],
        )
    finally:
        conn.close()
