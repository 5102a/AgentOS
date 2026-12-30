"""Fail-closed OpenDesign recommendation policy. No access to model credentials."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from receipts import UNLIMITED, bound_model
from sources import TTL, status

# Five personal tool projects bound to OpenDesign's 90-day unlimited text pool.
PROJECTS = (
    "AgentOS",
    "personal-skills",
    "aether-desk",
    "AgentAutomationPlatform",
    "spatial-workbench",
)
POOL = "unlimited"
EFFORTS = ("medium", "high", "xhigh", "max")
ROLES = ("primary", "alternate", "retry", "fallback")
SEAT_FIELDS = frozenset(
    {
        "model",
        "binding",
        "pool",
        "slot",
        "role",
        "effort",
        "max_attempts",
        "fallback_on",
    }
)
CHANNEL_FIELDS = frozenset({"max_attempts", "fallback_on", "retry", "modelFallback"})
RETRY_FIELDS = frozenset({"enabled", "maxRetries"})
# Recommendation, admission, execution, return and acceptance stay separate
# states. Nothing here advances past admission and nothing is ever dispatched.
STAGES = ("recommended", "admitted", "executing", "returned", "accepted")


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


@dataclass(frozen=True)
class UnlimitedProtection(Protection):
    policy_version: str
    guard_version: int
    wallet_enabled: bool
    workspace_tag: str
    current: Callable[[], bool]


def decision(q, model, now, proof=None):
    if q.get("source") != "vela" or q.get("manual"):
        return "人工或缺失读数不能确认扣费来源"
    if status(q, now) != "有效":
        return "额度预查已失效"
    if not model or not q.get("model") or bound_model(model) != q["model"]:
        return "模型与预查不匹配"
    if q.get("check") != "available" or q.get("task_check") != "ready":
        return "服务未明确确认可用"
    if q.get("funding") not in ("coding_plan", "wallet"):
        return "扣费来源不明确"
    if q["funding"] == "coding_plan" and not (
        q.get("covered") is True and q.get("eligible") is True
    ):
        return "模型未受编程额度覆盖"
    if isinstance(proof, UnlimitedProtection):
        if (
            type(proof.guard_version) is not int
            or proof.guard_version not in (1, 2)
            or (proof.guard_version == 1 and proof.wallet_enabled is not False)
            or type(proof.wallet_enabled) is not bool
        ):
            return "钱包契约无效"
        if (
            type(q.get("guard_version")) is not int
            or q.get("guard_version") != proof.guard_version
            or q.get("wallet_enabled") is not proof.wallet_enabled
            or q.get("workspace_tag") != proof.workspace_tag
            or q.get("tier") != "ultra_200"
            or q["funding"] != "coding_plan"
        ):
            return "计费证明绑定冲突"
        if now >= proof.expires:
            return "双重证明已过期"
        if not proof.current():
            return "凭据轮换、策略变更或证明撤销"
    elif (
        q.get("wallet_enabled") is not False
        or type(q.get("guard_version")) is not int
        or q.get("guard_version") != 1
    ):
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


def scoped(project):
    """Only these five projects carry the OpenDesign tightening."""
    return project in PROJECTS


def zero_fallback(channel):
    """The local AsterGate channel must not retry, fall back or switch models."""
    if not isinstance(channel, dict) or set(channel) != CHANNEL_FIELDS:
        return "本地通道字段越权或缺失"
    if type(channel["max_attempts"]) is not int or channel["max_attempts"] != 1:
        return "本地通道不允许重试"
    if not isinstance(channel["fallback_on"], list) or channel["fallback_on"]:
        return "本地通道不允许回退"
    retry = channel["retry"]
    if not isinstance(retry, dict) or set(retry) != RETRY_FIELDS:
        return "重试配置字段越权或缺失"
    if (
        retry["enabled"] is not False
        or type(retry["maxRetries"]) is not int
        or retry["maxRetries"] != 0
    ):
        return "本地通道不允许重试"
    if channel["modelFallback"] is not False:
        return "本地通道不允许模型回退"
    return None


def admit(project, seat, q, now, proof=None, channel=None):
    """Fail-closed admission of one seat. A denial has no substitute, no
    downgrade and no paid fallback. Other projects are left untouched."""
    if not scoped(project):
        return None
    if not isinstance(seat, dict) or set(seat) != SEAT_FIELDS:
        return "席位字段越权或缺失"
    model = seat["model"]
    if model not in UNLIMITED:
        return "模型不在 OpenDesign 无限三模型白名单"
    if not isinstance(seat["binding"], str) or bound_model(seat["binding"]) != model:
        return "客户端绑定与白名单型号不精确一致"
    if seat["pool"] != POOL:
        return "非无限池或付费池"
    if seat["slot"] != "omp":
        return "go02–go05 不得拼池或充当备用"
    if seat["role"] not in ROLES:
        return "席位角色未知"
    if seat["effort"] not in EFFORTS:
        return "强度不在合法目录"
    if type(seat["max_attempts"]) is not int or seat["max_attempts"] != 1:
        return "不允许重试"
    if not isinstance(seat["fallback_on"], list) or seat["fallback_on"]:
        return "不允许回退"
    if channel is None:
        return "缺 channel 通道证明"
    denied = zero_fallback(channel)
    if denied:
        return denied
    if not isinstance(proof, UnlimitedProtection):
        return "缺无限权益计费证明或路由证明"
    if not isinstance(q, dict) or q.get("model") not in UNLIMITED:
        return "预查模型不在无限三模型白名单"
    return decision(q, seat["binding"], now, proof)


def admission(project, seat, q, now, proof=None, channel=None):
    """Observation only. Reports the admission state and never a dispatch."""
    reason = admit(project, seat, q, now, proof, channel)
    return {
        "project": project,
        "scoped": scoped(project),
        "stage": "admitted" if reason is None else "denied",
        "reason": reason,
        "dispatch": False,
    }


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
    elif guard.get("source"):
        end = datetime.fromtimestamp(guard["expires"]).strftime("%H:%M:%S")
        line += f"{guard['source']} · 仅编程额度 · {end} 到期 · 仅推荐"
    else:
        line += "仅允许编程额度和会员赠送额度"
    audit = (guard or {}).get("last_review")
    if audit:
        when = datetime.fromtimestamp(audit["at"]).strftime("%m-%d %H:%M")
        line += f" · {when} 核对时密钥前缀匹配 {audit['matched']}/{audit['checked']}"
        if audit.get("api_wallet_display_zero"):
            line += "，API 钱包显示 $0.00，自动充值关闭"
    return line
