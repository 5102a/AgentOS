"""Pure shadow policy. Never yields a command, grant or execution request."""

import re

from fleet import LABEL, select
from opendesign_billing import window_check
from plan_only import decision
from receipts import bare_model, bound_model
from sources import status

CLIENTS = ("codex", "agy", "omp")
# Stable model-to-vendor attribution, verified after alias parsing. Never
# derive a vendor from a subscription, client, organization or task text.
VENDORS = {
    "gpt-6.3-astra": "openai",
    "gemini-4-neon": "google",
    "gemini-helium": "google",
    "deepseek-v4.1-flash-1214": "deepseek",
    "kimi-k3.2-flash": "moonshot",
    "minimax-m4": "minimax",
    "glm-5.4": "zhipu",
    "claude-opus-5.6": "anthropic",
    "claude-sonnet-5.6": "anthropic",
}
VENDOR_NAMES = frozenset(VENDORS.values())


def author_vendor(author, inventory=None):
    """Vendor of one verified author identifier (channel, model or vendor)."""
    if not isinstance(author, str) or not author:
        return None
    if author == "codex":
        return "openai"
    if author == "agy":
        return "google"
    if author == "omp":
        client = (inventory or {}).get("clients", {}).get("omp") or {}
        if client.get("matches") is not True:
            return None
        return VENDORS.get(bare_model(client.get("model")))
    name = bare_model(author)
    if name in VENDORS:
        return VENDORS[name]
    return name if name in VENDOR_NAMES else None


def author_vendors(author, inventory=None):
    """Every verified vendor of the actual author set (comma list or iterable).

    Any unresolved entry returns None so callers refuse to allocate instead of
    guessing a recusal. Never returns one vendor for a multi-vendor author set.
    """
    if isinstance(author, str):
        parts = [p.strip() for p in author.split(",") if p.strip()]
    elif isinstance(author, (list, tuple, set, frozenset)):
        parts = [str(p).strip() for p in author if str(p).strip()]
    else:
        parts = []
    if not parts:
        return None
    out = set()
    for part in parts:
        vendor = author_vendor(part, inventory)
        if vendor is None:
            return None
        out.add(vendor)
    return out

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


SWARM = r"(?i)(?<![\w-])/swarm\b|多智能体协作|多代理协作|多\s*Agent\s*协作"


def coordinated(text):
    return bool(re.search(SWARM, text))


def classify(text):
    # Guardrails scan the entire instruction, even when the verb comes first.
    text = text.strip()
    # A narrow linguistic exception for combining review conclusions. Keep
    # scanning the entire instruction for code merges and other side effects.
    guard_text = re.sub(
        r"合并(?:评审|审查|复核|验收)?结论(?=$|[，。；、,.;！!？?\n])", "汇总结论", text
    )
    if guard_text != text and re.search(
        r"\bgit\b|\bPR\b|分支|主干|提交到|仓库操作|代码合并|结论[.][A-Za-z]",
        text,
        re.IGNORECASE,
    ):
        guard_text = text
    for name, pat in RULES[:4]:
        if re.search(pat, guard_text, re.IGNORECASE):
            return name
    lead = re.split(
        r"[。！？\n]|\.\s",
        re.sub(r"^/swarm\s+", "", text, flags=re.IGNORECASE),
        maxsplit=1,
    )[0][:240]
    if re.search(
        r"独立审|审查|复核|评审|代码审计|\b(?:review|audit|independent verification)\b",
        lead,
        re.IGNORECASE,
    ):
        return "review"
    if re.search(RULES[5][1], lead, re.IGNORECASE):
        return "architecture"
    if re.search(
        r"批量|[两三四五六七八九十多\d]+个(?:指定)?仓库|\b(?:blind (?:challenge|question)|(?:author|create|generate|write)\s+\d+|test suite|synthetic (?:data|held.out)|counterexample design)\b",
        lead,
        re.IGNORECASE,
    ):
        return "batch"
    if re.search(
        r"^(?:核实|验证|复现|复检|核验(?!.*修复))|independent (?:measurement|statistical)|\b(?:audit|verify|verification of)\b",
        lead,
        re.IGNORECASE,
    ):
        return "review"
    if re.search(
        r"\b(?:research|diagnostic|experiment|evaluating|investigate|analysis|alternatives|explore|study)\b|^(?:分析|调研|梳理|调查|排查|定位|评估)",
        lead,
        re.IGNORECASE,
    ):
        return "research"
    if re.search(
        r"^(?:配置|建立|对接|初始化|安装|同步|适配|完善|实现|接入|开发|重构|修复|新增|build\b|develop\b|implement\b|design\b)",
        lead,
        re.IGNORECASE,
    ):
        return "build"
    for name, pat in RULES[4:]:
        if re.search(pat, text, re.IGNORECASE):
            return name
    if re.search(
        r"\b(?:propose|hypothesis|retrieval|search|diagnose|explore|compare)\b",
        lead,
        re.IGNORECASE,
    ):
        return "research"
    if re.search(
        r"\b(?:module|implementation|index|algorithm|pipeline|codebase)\b",
        lead,
        re.IGNORECASE,
    ):
        return "build"
    return "unknown"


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
    if kind == "review" and not author:
        block.append("独立审查需确认原作者，使用 --author")
        return result
    avoid = author_vendors(author, inventory) if author else set()
    if kind == "review" and author and avoid is None:
        block.append("原作者厂商无法核实")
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
    if screening and (inventory.get("vela_routes") or inventory.get("gift_advice")):
        # Vela is a planning channel only. It cannot expand project roles.
        result["vela_allowed"] = (
            "omp" in eligible
            and pin in (None, "vela")
            and not (kind == "review" and author == "omp")
            and not inventory.get("error")
        )
        result["vela_only"] = pin == "vela"
    cost = {"small": 1, "medium": 4, "large": 10}[size]
    urgent = priority == "urgent"

    def evaluate(i, name):
        def no(why):
            return {"reason": why, "score": None}

        if pin and name != pin:
            return no("已指定其他客户端")
        if name not in eligible:
            return no("不在允许的候选中")
        if kind == "review" and (
            name == author
            or (isinstance(author, (list, tuple, set, frozenset)) and name in author)
        ):
            return no("排除原作者")
        client = inventory.get("clients", {}).get(name)
        if not client:
            return no("未注册、停用或不可用")
        if (
            kind == "review"
            and avoid
            and author_vendor(client.get("model"), inventory) in avoid
        ):
            return no("排除原作者")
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
                reason = inventory.get("od_errors", {}).get(
                    bound_model(client["model"])
                )
                return no(
                    "仅套餐 · " + (reason or "无满足密钥归属、钱包保护和余量要求的套餐")
                )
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
            if selected is None:
                scores[name] = {"reason": "套餐证明或额度已变更", "score": None}
                continue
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


# These aliases parse explicit restrictions only. Eligibility still requires the
# live inventory, profile, project grant, allowance and payment protections.
ALIASES = {
    "gpt-6.3-astra": r"(?:gpt[- ]?6\.3[- ]?)?astra",
    "gemini-4-neon": r"(?:gemini[- ]?(?:4[- ]?)?)?neon",
    "gemini-helium": r"(?:gemini[- ]?(?:4[- ]?)?)?helium",
    "deepseek-v4.1-flash-1214": r"deepseek[- ]?v4\.1[- ]?flash[- ]?1214",
    "kimi-k3.2-flash": r"kimi[- ]?k?3\.2[- ]?flash",
    "minimax-m4": r"minimax[- ]?m4",
    "claude-opus-5.6": r"(?:claude[- ]?)?opus[- ]?5[.]6",
    "claude-sonnet-5.6": r"(?:claude[- ]?)?sonnet[- ]?5[.]6",
    "glm-5.4": r"glm[- ]?5\.4",
}
EFFORT_PATTERN = (
    r"extra[- ]?high|xhigh|high|medium|max|persistent|low|none|中等|高强度|最高|低强度"
)
MODEL_PATTERN = "|".join(ALIASES.values())
PIN = re.compile(
    rf"(?P<prefix>(?:只(?:允许)?(?:能)?(?:使用|用)|限定模型[：:]?|指定模型[：:]?|模型[：:]|仅(?:限使用|使用|用)|只选|(?:must|only)\s+use\b|use\s+only\b|\bmodel\s*[:=])[ \t]*)?"
    rf"(?P<name>{MODEL_PATTERN})(?![a-z0-9])(?:[- /（(]*(?P<level>{EFFORT_PATTERN})(?![a-z0-9]))?(?P<suffix>\s+only\b)?",
    re.IGNORECASE,
)


def exact(text, model=None, effort=None):
    models = {model} if model else set()
    levels = {effort} if effort else set()
    for hit in PIN.finditer(text):
        if not (hit["prefix"] or hit["suffix"]):
            continue
        models.add(
            next(
                k
                for k, v in ALIASES.items()
                if re.fullmatch(v, hit["name"], re.IGNORECASE)
            )
        )
        if hit["level"]:
            v = hit["level"].lower()
            levels.add(
                {
                    "extra high": "xhigh",
                    "extra-high": "xhigh",
                    "extrahigh": "xhigh",
                    "中等": "medium",
                    "高强度": "high",
                    "最高": "max",
                }.get(v, v)
            )
    if (
        re.search(r"(?:限定模型|指定模型|\bmodel)\s*[:：=]", text, re.IGNORECASE)
        and not models
    ):
        return {"conflict": True}
    if (
        len(models) > 1
        or len(levels) > 1
        or levels - {"medium", "high", "xhigh", "max", "persistent"}
    ):
        return {"conflict": True}
    return {k: next(iter(v)) for k, v in (("model", models), ("effort", levels)) if v}


def constrain(row, inv, lock, screening):
    if not lock:
        return row
    row["exact"] = lock
    if lock.get("conflict"):
        row["blockers"].append("指定模型或强度冲突，需确认")
        row.update(recommendation=None, alternate=None)
    elif not screening:
        # Baseline can only offer its actual default binding.
        picks = []
        for key in ("recommendation", "alternate"):
            name = row.get(key)
            if not name:
                continue
            binding = inv["clients"][name]
            model = (
                bound_model(binding["model"])
                if name == "omp"
                else binding["model"].removeprefix("astergate-local/").removesuffix("-high")
            )
            if lock.get("model", model) == model and (
                "effort" not in lock or binding.get("effort") == lock["effort"]
            ):
                picks.append(name)
        if row.get("recommendation") and not picks:
            row["blockers"].append("原推荐默认绑定不符合指定模型或强度")
        row["recommendation"], row["alternate"] = (picks + [None, None])[:2]
    return row
