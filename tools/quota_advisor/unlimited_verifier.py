"""In-process trust boundary for recommendation only.

The embedding operator supplies three read-only methods taking (slot, model):
pin returns independent current enrollment and endpoint policy, billing returns
an authenticated server projection (Vela preview and per-request contract),
route returns the authenticated local gateway's exhaustive effective targets.
Adapters must reject unknown/conflicting semantics before projection and return
stable snapshots until change or revocation. No file, CLI flag or self-declared
issuer can install an adapter. No adapter is configured by default.
"""

from copy import deepcopy
import hashlib
import json
import re

from opendesign_billing import unlimited_preview
from plan_only import POOL, UnlimitedProtection, decision, zero_fallback
from receipts import UNLIMITED, bound_model
from sources import TTL

IDENTITY = {"workspace", "account_id", "credential_generation", "slot", "exact_model"}
TARGET = IDENTITY | {
    "pool_id",
    "policy_version",
    "client_binding",
    "upstream_origin",
    "path",
}
CONTROLS = {"max_attempts", "retry_enabled", "model_fallback", "fallback_on"}
CONTRACT = IDENTITY | {
    "guard_version",
    "overage_allowed",
    "unlimited_entitlement_active",
    "entitlement_start",
    "entitlement_end",
    "expires_at",
    "preview",
}
STRONG = {"overage_blocked", "wallet_charge_blocked", "enforcement_scope"}
DURATION = 90 * 86400


class Denied(Exception):
    pass


def require(ok, reason):
    if not ok:
        raise Denied(reason)


def exact(obj, keys):
    return type(obj) is dict and obj.keys() == keys


def controls(path):
    require(
        type(path["max_attempts"]) is int
        and path["max_attempts"] == 1
        and path["retry_enabled"] is False,
        "路由允许重试",
    )
    require(
        path["model_fallback"] is False and path["fallback_on"] == [], "路由允许回退"
    )


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, allow_nan=False).encode()
    ).digest()


def verify_pin(pin, model):
    require(
        exact(pin, TARGET)
        and all(type(v) is str and v.strip() == v and v for v in pin.values()),
        "缺可信账号或端点绑定",
    )
    require(
        pin["slot"] == "omp"
        and pin["pool_id"] == POOL
        and model in UNLIMITED
        and pin["exact_model"] == model
        and bound_model(pin["client_binding"]) == model,
        "非无限池或客户端绑定不匹配",
    )
    require(
        re.fullmatch(r"https://[a-zA-Z0-9.-]+", pin["upstream_origin"])
        and re.fullmatch(r"/[a-zA-Z0-9_/-]+", pin["path"]),
        "上游端点无效",
    )


def verify_billing(pin, bill, model, now):
    require(type(bill) is dict, "缺计费证明")
    version = bill.get("guard_version")
    require(type(version) is int and version in (1, 2), "计费契约版本无效")
    require(
        exact(bill, CONTRACT | (STRONG if version == 2 else set())),
        "计费证明字段缺失或冲突",
    )
    require(
        all(bill[k] == pin[k] for k in IDENTITY), "计费空间、账号、凭据代次或模型不匹配"
    )
    require(bill["overage_allowed"] is False, "未禁止超额")
    start, end, expires = (
        bill[k] for k in ("entitlement_start", "entitlement_end", "expires_at")
    )
    require(
        all(type(t) is int for t in (start, end, expires))
        and end - start == DURATION
        and start <= now < end
        and bill["unlimited_entitlement_active"] is True,
        "90 天无限权益无效",
    )
    require(now < expires, "计费证明已过期")
    try:
        row = unlimited_preview(
            bill["preview"], pin["workspace"], pin["account_id"], model, now
        )
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        raise Denied("计费预查或套餐绑定无效") from None
    require(row["generated"] >= start, "预查早于权益起点")
    require(
        type(row["wallet_enabled"]) is bool
        and (
            row["wallet_enabled"] is False
            if version == 1
            else bill["enforcement_scope"] == "per_request"
            and bill["overage_blocked"] is True
            and bill["wallet_charge_blocked"] is True
        ),
        "未证实逐请求禁止 API 钱包扣费",
    )
    row["guard_version"] = version
    return row, min(row["generated"] + TTL, row["until"], end, expires)


def verify_route(pin, route, now):
    require(
        exact(route, TARGET | CONTROLS | {"channel", "expires_at", "paths"}),
        "缺路由证明或 channel",
    )
    require(not zero_fallback(route["channel"]), "channel 缺失或允许重试回退")
    paths = route["paths"]
    require(
        type(paths) is list
        and paths
        and all(exact(p, TARGET | CONTROLS) for p in paths),
        "允许路径为空或不完整",
    )
    for path in [route, *paths]:
        require(
            path["credential_generation"] == pin["credential_generation"],
            "凭据代次轮换",
        )
        require(
            all(path[k] == pin[k] for k in TARGET), "路由跨池、账号或端点绑定不匹配"
        )
        controls(path)
    require(
        type(route["expires_at"]) is int and now < route["expires_at"], "路由证明已过期"
    )
    return len(paths)


def _issue(source, model, now):
    require(source is not None, "缺计费证明与路由证明")

    def read():
        return (
            source.pin("omp", model),
            source.billing("omp", model),
            source.route("omp", model),
        )

    try:
        pin, bill, route = deepcopy(read())
    except Exception:
        raise Denied("受信证明读取失败") from None
    verify_pin(pin, model)
    row, billing_deadline = verify_billing(pin, bill, model, now)
    count = verify_route(pin, route, now)
    snapshot = digest((pin, bill, route))
    # Bind the preview and score cache to this exact entitlement and generation.
    row["scope"] = snapshot.hex()

    def current():
        try:
            return digest(read()) == snapshot
        except Exception:
            return False

    proof = UnlimitedProtection(
        scope=row["scope"],
        model=pin["client_binding"],
        checked=now,
        expires=min(billing_deadline, route["expires_at"]),
        routes=count,
        matched=count,
        api_wallet_denied=True,
        funding="coding_plan",
        policy_version=pin["policy_version"],
        guard_version=row["guard_version"],
        wallet_enabled=row["wallet_enabled"],
        workspace_tag=row["workspace_tag"],
        current=current,
    )
    reason = decision(row, proof.model, now, proof)
    require(not reason, reason)
    # Never splice another account, generation, policy or endpoint into a round.
    cohort = digest({k: pin[k] for k in TARGET - {"client_binding", "exact_model"}})
    return row, proof, route["channel"], cohort


def issue(source, model, now):
    """Preserve the single-binding verifier interface."""
    return _issue(source, model, now)[:3]


def attach(inv, source, now):
    """Index all models independently. Expose only the exact active binding."""
    client = inv["clients"].get("omp", {})
    index, errors = {}, {}
    inv["od_cohorts"] = {}
    inv.update(od_index=index, od_errors=errors, od_routes={})
    for model in UNLIMITED:
        try:
            row, proof, channel, cohort = _issue(source, model, now)
        except Denied as exc:
            errors[model] = str(exc)
            continue
        except Exception:
            errors[model] = "受信证明读取或格式异常"
            continue
        inv["od_cohorts"][model] = cohort
        index["omp", model, proof.policy_version] = (row, proof)
        if client.get("matches") is True and client.get("model") == proof.model:
            if "channel" in client and (
                zero_fallback(client["channel"]) or client["channel"] != channel
            ):
                errors[model] = "客户端 channel 与网关冲突"
                continue
            client["channel"] = channel
            inv["od_preview"] = row
            inv["od_routes"]["omp"] = proof
        else:
            errors[model] = "非当前精确客户端绑定"
