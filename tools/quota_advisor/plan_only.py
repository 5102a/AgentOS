"""Fail-closed OpenDesign recommendation policy. No access to model credentials."""

from dataclasses import dataclass
from datetime import datetime

from sources import TTL, status


@dataclass(frozen=True)
class Protection:
    """Only an independent verifier of the live route may supply this in memory.

    Scope includes the workspace, exact model and preview time. All selectable
    upstreams, including retries, must be covered by the same enforced limit.
    Neither a settings flag nor a quota snapshot is a protection assertion.
    """

    scope: str
    model: str
    checked: int
    expires: int
    routes: int
    matched: int
    api_wallet_denied: bool
    funding: str


def decision(q, model, now, proof=None):
    if q.get("source") != "vela" or q.get("manual"):
        return "人工或缺失读数不能确认扣费来源"
    if status(q, now) != "有效":
        return "额度预查已失效"
    if not model or not q.get("model") or not model.endswith("/" + q["model"]):
        return "模型与预查不匹配"
    if q.get("check") != "available" or q.get("task_check") != "ready":
        return "服务未明确确认可用"
    if q.get("funding") not in ("coding_plan", "wallet"):
        return "扣费来源不明确"
    if q["funding"] == "coding_plan" and not (
        q.get("covered") is True and q.get("eligible") is True
    ):
        return "模型未受编程额度覆盖"
    if q.get("wallet_enabled") is not False or q.get("guard_version") != 1:
        return "未证实服务端已禁用 API 钱包"
    if (
        not isinstance(proof, Protection)
        or not proof.scope
        or proof.scope != q.get("scope")
        or proof.model != model
        or not 0 <= now - proof.checked < TTL
        or proof.checked < q.get("generated", now)
        or not now < proof.expires <= proof.checked + TTL
        or proof.routes < 1
        or proof.matched != proof.routes
        or proof.api_wallet_denied is not True
    ):
        return "未核实全部路由与重试密钥的归属和钱包保护"
    if q["funding"] == "coding_plan":
        if proof.funding != "coding_plan":
            return "实际扣费与编程额度预查不一致"
    elif not (
        proof.funding == "member_gift"
        and q.get("gift", 0) > 0
        and q.get("gift_until", 0) > now
    ):
        return "未独立确认仅使用会员赠送额度"
    return None


def describe(q, inv, now, audit=None):
    client = inv.get("clients", {}).get("omp", {})
    reason = decision(q, client.get("model"), now, inv.get("od_protection"))
    if not client.get("matches"):
        reason = "客户端或模型绑定未核实"
    result = {
        "mode": "plan_only",
        "allowed_sources": ["coding_plan", "member_gift"],
        "api_wallet_allowed": False,
        "protected": reason is None,
        "reason": reason,
    }
    if reason is None:
        result["expires"] = inv["od_protection"].expires
    # Historical observations only. Do not use them to authorize any route.
    if isinstance(audit, dict):
        fields = ("at", "checked", "matched")
        if all(type(audit.get(k)) is int for k in fields) and (
            0 < audit["at"] <= now
            and 0 <= audit["matched"] <= audit["checked"] <= 10000
        ):
            result["last_review"] = {k: audit[k] for k in fields}
            if (
                audit.get("api_wallet_display_zero") is True
                and audit.get("auto_top_up") is False
            ):
                result["last_review"].update(
                    api_wallet_display_zero=True, auto_top_up=False
                )
    return result


def notice(guard):
    line = "OpenDesign 仅套餐 · "
    if not guard or not guard.get("protected"):
        line += "OMP 已排除 · " + ((guard or {}).get("reason") or "缺少保护证明")
    else:
        line += "仅允许编程额度和会员赠送额度"
    audit = (guard or {}).get("last_review")
    if audit:
        when = datetime.fromtimestamp(audit["at"]).strftime("%m-%d %H:%M")
        line += f" · {when} 核对时密钥前缀匹配 {audit['matched']}/{audit['checked']}"
        if audit.get("api_wallet_display_zero"):
            line += "，API 钱包显示 $0.00，自动充值关闭"
    return line
