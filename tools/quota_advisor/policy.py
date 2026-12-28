"""Pure shadow policy. Never yields a command, grant or execution request."""

import re

from fleet import LABEL, select
from opendesign_billing import window_check
from plan_only import decision
from sources import status

CLIENTS = ("codex", "agy", "omp")
LABELS = {
    "codex": "Codex",
    "agy": "AGY · Gemini",
    "third": "AGY · 第三方",
    "omp": "OpenDesign",
    "router": "OpenRouter",
}
KINDS = {
    "architecture": ("架构与复杂排错", "planner", [100, 86, 53], 85),
    "research": ("读仓与分析", "planner", [91, 97, 75], 80),
    "batch": ("批量补测与文档", "builder", [88, 91, 97], 80),
    "build": ("功能实现", "builder", [96, 93, 90], 88),
    "review": ("独立审查", "reviewer", [98, 96, 72], 90),
    "local": ("本地固定检查", None, [], 0),
    "media": ("图像与视频", None, [], 0),
    "decision": ("短句判断", None, [], 0),
    "hold": ("需人工确认", None, [], 0),
    "unknown": ("待分类", None, [], 0),
}
SPECIAL = {
    "unknown": "缺少可靠的任务类型，请指定 --type",
    "hold": "涉及授权或外部变更，交还负责人确认",
    "local": "仅建议使用已授权的本地工具",
    "media": "媒体单独核价，核实授权、入口、规格与期限",
    "decision": "仅考虑已获准的专用判断入口，核实费用与最小输入",
}
RULES = [
    (
        "hold",
        "生产环境|合并|发布|部署|转账|扣款|删除|授权|权限变更|推送|上线|deploy|publish|merge|payment|release",
    ),
    (
        "local",
        r"只在本地|禁止外发|本地限定|离线校验|^(?:运行|执行|跑|检查|run )?(?:构建|编译|格式化|全量测试|单测|单元测试|cargo (?:test|check|fmt)|npm test|pytest)(?:$|[，。 ])",
    ),
    ("media", "生成图片|生成视频|出图|文生图|文生视频"),
    ("decision", "短句分类|证据打分|记忆判断"),
    ("review", "独立审|审查|复核|评审|代码审计|review"),
    ("architecture", "架构|死锁|并发错误|疑难|内存泄漏|竞态|architecture|deadlock"),
    (
        "batch",
        "批量|补测|补充测试|补单测|编写测试|补文档|样板|写单测|生成单元测试|boilerplate",
    ),
    (
        "research",
        "读仓|阅读|通读|调研|梳理|分析|定位|调查|排查|查阅|research|analy[sz]e|investigate",
    ),
    (
        "build",
        "新增|开发|接入|实现|改造|修复|重构|适配|完善|优化|增加|集成|implement|refactor|fix|build",
    ),
]


def classify(text):
    return next(
        (name for name, pat in RULES if re.search(pat, text.strip(), re.IGNORECASE)),
        "unknown",
    )


def suggest(
    kind,
    inventory,
    quota,
    now,
    *,
    size="medium",
    priority="normal",
    author=None,
    pin=None,
    local=False,
    project=None,
    tree=None,
    current=None,
    screening=False,
):
    label, role, fit, minimum = KINDS[kind]
    result = {
        "mode": "observe",
        "kind": kind,
        "label": label,
        "role": role,
        "size": size,
        "priority": priority,
        "recommendation": None,
        "alternate": None,
        "reasons": {},
        "current": current if current in CLIENTS else None,
        "blockers": [],
    }
    block = result["blockers"]
    if local or not role:
        block.append(SPECIAL["local" if local else kind])
        return result
    if kind == "review" and author not in CLIENTS:
        block.append("独立审查需确认原作者，使用 --author")
        return result
    eligible = set(CLIENTS)
    if project:
        space = inventory.get("spaces", {}).get(project)
        if not space or not space.get("enabled"):
            block.append("未登记或已停用的项目")
            return result
        eligible.intersection_update(space["agents"])
        grant = inventory.get("roles", {}).get(project, {}).get(role)
        if not grant:
            block.append("未配置工厂角色，仅供项目规划")
        else:
            eligible.intersection_update(grant["agents"])
            if not grant.get("native"):
                block.append("角色未开放原生调用")
        target = space
        if tree and tree != space.get("root"):
            target = next(
                (
                    d
                    for name, d in inventory["spaces"].items()
                    if d.get("root") == tree
                    and name in (grant or {}).get("worktrees", [])
                    and d.get("enabled")
                ),
                None,
            )
            if target:
                eligible.intersection_update(target["agents"])
            else:
                block.append("工作树未获得角色授权")
        if not target or not target.get("read"):
            block.append("工作区读取未开放")
    else:
        block.append("通用估算，未检查具体项目")
    cost = {"small": 1, "medium": 4, "large": 10}[size]
    urgent = priority == "urgent"

    def evaluate(i, name):
        def no(why):
            return {"reason": why, "score": None}

        if pin and name != pin:
            return no("已指定其他客户端")
        if name not in eligible:
            return no("不在允许的候选中")
        if kind == "review" and name == author:
            return no("排除原作者")
        client = inventory.get("clients", {}).get(name)
        if not client:
            return no("未注册、停用或不可用")
        if not client["matches"]:
            return no("模型绑定与计费组不匹配")
        if screening:
            return {"reason": "通过客户端检查", "screened": True, "score": None}
        if fit[i] < minimum:
            return no("低于任务适配门槛")
        slot = name
        proof = inventory.get("od_protection")
        if name == "omp" and "od_routes" in inventory:
            slot = select(quota, inventory, now, cost, priority)
            if not slot:
                return no("仅套餐 · 无满足密钥归属、钱包保护和余量要求的套餐")
            proof = inventory["od_routes"][slot]
        q = quota.get(slot, {})
        state = status(q, now)
        if state not in ("有效", "人工快照"):
            return no(state)
        if name == "omp":
            denied = decision(q, client["model"], now, proof)
            if denied:
                return no("仅套餐 · " + denied)
            if q["funding"] == "wallet":
                # A gift has its own expiry and no weekly window.
                budget = inventory.get("od_week_value")
                if not budget or q["gift"] < (cost + 8) * budget / 100:
                    return no("会员赠送余额不足或无法估算")
                if priority == "background":
                    return no("后台任务保留会员赠送额度")
                return {
                    "score": fit[i] - 8,
                    "model": client["model"],
                    "estimated_week_pp": None,
                    "reason": "仅会员赠送额度，已核对钱包禁用及路由",
                }
            denied = window_check(q, cost)
            if denied:
                return no(denied)
        if not q.get("reset"):
            return no("缺少周重置时间")
        reserve = 0 if urgent else (20, 12, 8)[i]
        if q["week"] < cost + reserve:
            return no("周额度不足或触及保留线")
        if name == "agy" and "short" not in q:
            return no("缺少短窗")
        if "short" in q and q["short"] < cost * 2 + (0 if urgent else 5):
            return no("5 小时额度不足")
        hours = (q["reset"] - now) / 3600
        d = q["week"] - cost - reserve - 100 * min(hours / 168, 1)
        if priority == "background" and d <= 0:
            return no("后台任务等待富余量")
        weight = 0.25 if urgent else 0.4 if kind in ("architecture", "batch") else 1
        bonus = (
            min(12, 0.15 * max(0, d))
            if hours >= {"small": 0.1, "medium": 0.5, "large": 2}[size]
            else 0
        )
        delta = weight * (bonus - min(14, 0.20 * max(0, -d)))
        return {
            "score": round(fit[i] + delta, 2),
            "model": client["model"],
            "estimated_week_pp": cost,
            "estimated_short_pp": cost * 2 if "short" in q else None,
            "reason": f"适配 {fit[i]}，额度调整 {delta:+.1f}，预计周余 {q['week'] - cost:.1f}%",
        }

    scores = result["reasons"]
    if screening:
        result["reasons"] = {k: evaluate(i, k) for i, k in enumerate(CLIENTS)}
        return result
    for i, name in enumerate(CLIENTS):
        scores[name] = evaluate(i, name)
        if (
            name == "omp"
            and scores[name]["score"] is not None
            and "od_routes" in inventory
        ):
            selected = select(quota, inventory, now, cost, priority)
            scores[name]["account"] = selected
            scores[name]["reason"] = LABEL[selected] + " · " + scores[name]["reason"]
    order = sorted(
        (a for a in CLIENTS if scores[a]["score"] is not None),
        key=lambda a: -scores[a]["score"],
    )
    if not order:
        block.append("等待指定客户端" if pin else "无合格候选，等待复核")
        return result
    if (
        current in order
        and scores[order[0]]["score"] - scores[current]["score"] < 5
        and kind != "review"
    ):
        order.remove(current)
        order.insert(0, current)
        scores[current]["reason"] += "，优先保持上下文"
    if "omp" in order[:2] and scores["omp"].get("account"):
        result["opendesign_slot"] = scores["omp"]["account"]
    result.update(
        recommendation=order[0], alternate=order[1] if len(order) > 1 else None
    )
    return result
