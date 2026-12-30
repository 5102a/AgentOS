"""Local-only snapshots and command output. No task excerpts or raw diagnostics."""

from datetime import datetime
from html import escape

import jury
import planning
import ultra_gift
from fleet import LABEL, table, window
from outcomes import describe as outcomes_text
from plan_only import notice
from policy import KINDS, LABELS
from selection import MODES, STRATEGIES
from vela_routes import WARNING


def clock(t):
    return datetime.fromtimestamp(t).strftime("%m-%d %H:%M") if t else "未提供"


def name(a):
    return "OMP · OpenDesign" if a == "omp" else LABELS.get(a, "—")


def readings(k, x):
    if k == "omp" and x.get("source") == "vela":
        val = f"7 天余 {x['week']:.2f}%" if "week" in x else "编程窗口未知"
        if "short" in x:
            val += f" · 5h 余 {x['short']:.2f}%"
        more = "Vela · 周重置 " + clock(x.get("reset"))
        label = {
            "coding_plan": "编程额度",
            "gateway": "网关决定",
            "wallet": "钱包来源待核实",
        }.get(x.get("funding"), "未知")
        more += " · 预查 " + label
        if "gift" in x:
            more += f" · 会员赠送 ${x['gift']:.4f}"
            if "recharge_usd" in x:
                more += f" · 充值 ${x['recharge_usd']:.4f}"
        elif "display_balance" in x:
            more += f" · 未分类余额 ${x['display_balance']:.4f}"
        if x.get("needs_login"):
            more += " · 请重新登录"
        if x.get("check") == "insufficient" or x.get("task_check") == "insufficient":
            more += " · 额度不足"
        return val, more
    if not x or "at" not in x:
        return "暂无数据", "检查登录与连接"
    if k == "router":
        cap = x.get("cap")
        return (
            f"账户 ${x['wallet']:.4f}",
            f"密钥剩余上限 ${cap:.4f}" if cap is not None else "密钥未单列上限",
        )
    val = f"周余 {x['week']:.2f}%"
    more = "周重置 " + clock(x.get("reset"))
    if "short" in x:
        val += f" · 5h 余 {x['short']:.2f}%"
        more += " · 短窗 " + clock(x.get("short_reset"))
    if k == "omp":
        if x.get("needs_login"):
            more += " · Vela 待登录"
        elif x.get("auto_failed"):
            more += " · 自动查询失败"
        val += f" · 赠送 ${x['gift']:.2f}"
        more += " · 月余量 " + (
            f"${x['monthly']:g}" if x.get("monthly") is not None else "待核实"
        )
        if x.get("until"):
            more += " · 赠送到期 " + clock(x["until"])[:5]
    return val, more


def summary(data):
    lines = ["AgentOS · 仅推荐，不派单　" + clock(data["at"])]
    if data.get("route_id"):
        lines.append(
            f"路由记录 #{data['route_id']} · 查看详情 agentos route --history --route-id {data['route_id']}"
        )
    if data.get("history_error"):
        lines.append("路由记录或历史页更新失败，请核查本地历史")
    if data.get("schema") == "agentos.route/v1":
        lines.append(
            "项目选型 · " + (data["role"] or "待分类") + " · " + data["size"]
            if data["scope"] != "generic"
            else "通用选型 · 未核对项目角色"
        )
        if data.get("execution_blockers"):
            lines.append("执行限制 · " + " · ".join(data["execution_blockers"]))
        if data.get("notice"):
            lines.append(data["notice"])
    if "selection" in data:
        x = data["selection"]
        lines.append(
            f"{data['label']} · {MODES[x['mode']]} · {STRATEGIES[x['strategy']]} · {x['reason']}"
        )
        if "degradation_tier" in x:
            lines.append(
                "路由层级 · "
                + x["degradation_tier"]
                + " · Go 窗口 "
                + x["go_pool_status"]
            )
            for slot, reason in x["degradation_reasons"].items():
                lines.append(f"{slot} · {reason}")
            if x["unlimited_order"]:
                lines.append(
                    "无限池候选顺序（仅推荐） · " + " → ".join(x["unlimited_order"])
                )
        for seat in x.get("admission", {}).get("seats", []):
            if seat.get("source"):
                lines.append(
                    f"{seat['model']} · {seat['source']} · {clock(seat['expires'])} 到期 · 仅推荐"
                )
        for model, reason in x.get("od_errors", {}).items():
            lines.append(f"{model} · {reason}")
        lines.extend(planning.lines(x.get("planning")))
        if x.get("panel"):
            if x.get("planning", {}).get("packet"):
                lines.append("原项目准入 · " + x["status"] + " · 不派发原任务")
                return "\n".join(lines)
            lines.append("原项目筛选结果")
            lines.extend(jury.describe(x))
            return "\n".join(lines)
        for index, p in enumerate(x["selected"], 1):
            lines.append(f"{index}. " + option_text(p))
            for pool, windows in {
                r["pool"]: r["projected"] for r in p["parts"]
            }.items():
                lines.append(
                    f"   预留本次预算后可规划 ${windows['spendable_usd']:.2f}"
                    if pool == ultra_gift.POOL
                    else f"   {LABEL.get(pool, pool)} 预计周余 {windows['week']:.1f}%"
                    + (
                        f" · 5h 余 {windows['short']:.1f}%"
                        if "short" in windows
                        else ""
                    )
                )
        if any(p.get("band") == "gift_hold" for p in x.get("candidates", [])):
            lines.append("本轮保留 Ultra 赠额 · 专项未获明确评分支持")
        if x.get("alternate"):
            alt = next(p for p in x["candidates"] if p["id"] == x["alternate"])
            lines.append("跨池备选 · " + option_text(alt))
        for lost, ident in x.get("solo_after_loss", {}).items():
            solo = next(p for p in x["candidates"] if p["id"] == ident)
            lines.append(f"{lost} 不可用时复核单独接手 · " + option_text(solo))
        if x["shortfall"]:
            lines.append(f"缺 {x['shortfall']} 个，未用重复模型或不合格方案填充")
        if x["mode"] == "top" and x["shortfall"]:
            excluded = [
                p
                for p in x.get("candidates", [])
                if p not in x["selected"] and p.get("band") != "gift_hold"
            ]
            if excluded:
                lines.append(
                    "未入选，仅供核对 · " + "、".join(option_text(p) for p in excluded)
                )
        if x["mode"] == "top":
            lines.append("列表是替代选项，Neon 和 Helium 共享额度。")
        lines.append(f"候选生成 · {x['generator']}　决策评分 · {x['judge']}")
        if x.get("generation_note"):
            lines.append(x["generation_note"])
        if any(p["band"] == "gift" for p in x["selected"]):
            lines.append(ultra_gift.WARNING)
        if any(
            r.get("funding") == "coding_plan" and r["client"] == "vela"
            for p in x["selected"]
            for r in p["parts"]
        ):
            lines.append(WARNING)
        if x.get("wait") is not None:
            lines.append(f"等待偏好 {x['wait']:.1f}% · 偏好不代表成功率")
        return "\n".join(lines)
    if data.get("inventory_error"):
        lines.append("客户端登记不可用，推荐暂停")
    lines.append(notice(data.get("opendesign_policy")))
    for row in data.get("opendesign_accounts", []):
        lines.append(
            "　".join(
                [
                    row["label"],
                    "网关 " + row.get("gateway", "—"),
                    row["binding"],
                    "API 钱包预查 " + row.get("api_wallet_preview", "未知"),
                    "5h " + window(row, "short"),
                    "7 天 " + window(row, "week"),
                    row["reason"] or "可参与排序",
                    "Vela 可查询 " + "、".join(row["vela_models"])
                    if row.get("vela_models")
                    else "",
                    *([row["gift_note"]] if row.get("gift_note") else []),
                ]
            )
        )
    if "quota" in data:
        for k, label in LABELS.items():
            x = data["quota"].get(k, {})
            lines.append(
                "　".join(
                    [
                        label,
                        x.get("state", "未采集"),
                        *readings(k, x),
                        "采样 " + clock(x.get("at")),
                    ]
                )
            )
        lines.append("AGY 第三方组未绑定。OpenRouter 仅用于专用判断。")
        if data.get("paused"):
            lines.append("自动刷新已暂停，手动查询仍可用")
        if "active_count" in data:
            lines.append(
                f"工作台已刷新 · {data['active_count']} 项进行中 · 选型请用 agentos route"
            )
    else:
        if data.get("current"):
            lines.append("当前关联　" + name(data["current"]))
        lines.append(
            f"{data['label']}　首选 {name(data['recommendation'])}　备选 {name(data['alternate'])}"
        )
        for k, item in data["reasons"].items():
            lines.append(f"{name(k)}　{item['reason']}")
        if data["recommendation"]:
            row = data["reasons"][data["recommendation"]]
            if row.get("estimated_week_pp") is not None:
                lines.append(
                    f"首选周用量估算 {row['estimated_week_pp']} 个百分点，来自初始假设"
                )
        lines.extend(data["blockers"])
        if "hybrid" in data:
            lines.append(comparison(data))
            h = data["hybrid"]
            if h.get("wait") is not None:
                lines.extend("  " + option_text(p) for p in h["plans"])
                lines.append(f"  等待 · 偏好 {h['wait']:.1f}%　相对偏好不代表成功率")
        if "vela_comparison" in data:
            trial = data["vela_comparison"]
            lines.append("Vela · " + trial["status"] + " · " + trial.get("source", ""))
            for x in trial.get("ranking", []):
                grade = (
                    f"偏好 {x['preference']:.2f}%"
                    if x["preference"] is not None
                    else f"本地 {x['local']:.2f}"
                )
                lines.append(f"  {x['label']} · {grade} · {x['priority_reason']}")
            if trial.get("wait") is not None:
                lines.append(f"  等待 · 偏好 {trial['wait']:.2f}%")
            for m, why in trial.get("omitted", {}).items():
                lines.append(f"  {m} · {why}")
    if data.get("codex_meter"):
        lines.append(meter_text(data))
    if data.get("gemini_meter"):
        lines.append(gemini_text(data))
    if data.get("outcomes"):
        lines.append(outcomes_text(data["outcomes"]))
    return "\n".join(lines)


def card(key, x):
    val, more = readings(key, x)
    state = x.get("state", "未采集")
    good = state in ("有效", "人工快照")
    end = min(
        [x.get("at", 0) + x.get("ttl", 0)]
        + [x[k] for k in ("reset", "short_reset", "until") if x.get(k)]
    )
    if x.get("generated"):
        end = min(end, x["generated"] + 120)
    meter = (
        f'<meter min="0" max="100" value="{x["week"]}"></meter>' if "week" in x else ""
    )
    return f"""<article><div class="row"><b>{LABELS[key] + (" · Ultra" if key == "omp" and x.get("tier") == "ultra_200" else "")}</b>
    <span class="{"good" if good else "warn"}" data-end="{end if good else 0}">{state}</span></div>
    <strong>{val}</strong>{meter}<small>{more}</small><small>采样 {clock(x.get("at"))}</small></article>"""


def line(p):
    title = escape(p["project"] + " / " + p["task"])
    current = name(p.get("current"))
    last = escape(p.get("last_request", "尚未查询"))
    return f"""<section><div><b>{title}</b><small>{escape(p["label"])} · 当前 {current}</small></div>
        <div>最近查询 · 历史快照</div><div>{last}</div></section>"""


STYLE = """
*{box-sizing:border-box}body{background:#f3f5f3;color:#183a3c;font:15px/1.6 -apple-system,BlinkMacSystemFont,sans-serif;margin:auto;max-width:1200px;padding:26px;font-variant-numeric:tabular-nums}
header,.row{display:flex;justify-content:space-between;gap:10px;align-items:center;flex-wrap:wrap}
header{border-bottom:1px solid #bed0cd;padding-bottom:10px}h1{font-size:30px;margin:20px 0 3px}h2{font-size:19px;margin:28px 0 10px}
small{display:block;color:#536c6d;font-size:13px}article,section,footer{background:white;padding:16px 19px;border:1px solid #d9e2df;border-radius:12px;overflow-wrap:anywhere}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(320px,100%),1fr));gap:12px;margin-top:20px}
strong{display:block;font-size:21px;margin:9px 0}meter{width:100%;display:block;margin:0 0 10px;accent-color:#097660}
span{font-size:13px;padding:2px 9px;border-radius:6px}.good{background:#e0f4e9;color:#07634e}.warn{background:#ffead5;color:#8d4015}
section{display:grid;grid-template-columns:1fr .9fr 2fr;gap:15px;margin-bottom:8px}.pick{color:#02725a}.note{color:#85511b}
summary{cursor:pointer}details p{font-size:14px;margin:4px 0}#notice{background:#183d3e;border-radius:10px;padding:13px 16px;color:white;margin:16px 0}
footer{margin-top:20px}code{background:#e8f1ee;padding:2px 6px;border-radius:4px}p{margin:6px 0}
@media(max-width:800px){body{padding:15px}section{grid-template-columns:1fr 1fr;gap:8px}section div:last-child{grid-column:1/-1}}
"""
SCRIPT = """
const tick=()=>{
 const n=Date.now()/1000;
 for(const el of document.querySelectorAll('[data-end]')){
  if(+el.dataset.end && n>=+el.dataset.end){el.textContent='已过期';el.className='warn'}
 }
 const tip=document.getElementById('notice');
 if(n>=Number(tip.dataset.limit)){
  tip.textContent='额度快照已过期，请重新查询。';
  for(const item of document.querySelectorAll('.pick'))item.style.color='#82654a'
 }
};tick();setInterval(tick,5000);
"""


def valid_until(data):
    q = data["quota"]
    # Invalidate the recommendations as soon as a contributing source expires.
    deadlines = [data["at"] + 120, data.get("hybrid_until", data["at"] + 120)]
    guard = data.get("opendesign_policy", {})
    if guard.get("protected"):
        deadlines.append(guard["expires"])
    for k in (
        "codex",
        "agy",
        "omp",
        *(x["slot"] for x in data.get("opendesign_accounts", []) if x["protected"]),
    ):
        row = q.get(k, {})
        if row.get("state") in ("有效", "人工快照"):
            deadlines.append(row["at"] + row["ttl"])
            deadlines.extend(
                row[v] for v in ("reset", "short_reset", "until") if row.get(v)
            )
    if q.get("omp", {}).get("state") == "有效" and q["omp"].get("generated"):
        deadlines.append(q["omp"]["generated"] + 120)
    return min(deadlines)


def dashboard(data, plans, examples):
    q = data["quota"]
    tip = (
        "客户端状态读取失败，已暂停推荐。"
        if data["inventory_error"]
        else "仅观察 · 不修改负责人、模型与权限。任务分别估算，未预留额度。"
    )
    if q.get("omp", {}).get("needs_login"):
        tip += (
            " OpenDesign 等待登录，请运行工作台目录下的「OpenDesign额度登录.command」。"
        )
    elif q.get("omp", {}).get("auto_failed") or q.get("omp", {}).get("error"):
        tip += " OpenDesign 自动读取失败，请检查登录及网络。"
    if data.get("paused"):
        tip += " 自动刷新已暂停。"
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'">
<title>AgentOS · 额度与推荐</title><style>{STYLE}</style>
<header><b>AgentOS　/　工作台</b><small>本地快照　{clock(data["at"])}　设备时间</small></header>
<div class="row"><h1>额度与推荐</h1><a href="./路由历史.html">查看路由历史与统计 →</a></div><small>工作台首页自动更新。此详情页展示打开时的快照。</small>
<div id="notice" data-limit="{valid_until(data)}">{tip}</div>
<p class="note">{escape(notice(data.get("opendesign_policy")))}</p>
<div class="grid">{"".join(card(k, q.get(k, {})) for k in LABELS)}</div>
{table(data)}
<p>{escape(journal_text(data))}</p><p>{escape(outcomes_text(data.get("outcomes")))}</p>
<h2>进行中的任务 · {len(plans)}</h2>{"".join(map(line, plans)) or "没有进行中的任务。"}
<small>仅展示本次任务最近一次主动查询的历史记录，额度刷新不重新选型。请用 agentos route 查询当前建议。</small>
{meter_table(data)}{gemini_table(data)}{attention_table(data)}{outcome_table(data)}
<footer><b>如何复查</b><p>任务实绩 <code>agentos feedback 项目 任务</code> · 按实际执行模型填写验收结果，未知用量不归因。</p><p>刷新额度 <code>agentos quota --refresh</code>　本地缓存对照 <code>agentos route 项目 任务 --cached</code> · 仅显式 --decide 会请求模型评分，可能计费</p>
<p>前台监控 <code>agentos quota --watch</code>　每两分钟检查，按 Ctrl+C 停止。</p>
<small>周消耗为预算估计，达到同类实耗样本门槛后校准。百分比只在各自窗口内比较。过期或读取失败时保留旧值供参考。</small>
<small>AGY 第三方组当前未绑定。OpenDesign 优先读取 Vela 实时预查，手动读数另行标明。仅套餐策略约束推荐。独立调用与网关执行仍须单独保护。OpenRouter 仅供专用判断。</small></footer>
<script>{SCRIPT}</script></html>"""


def option_text(plan):
    def part(r):
        scope = {"full": "", "key": "关键判断", "implementation": "实现与验证"}[
            r["scope"]
        ]
        return " ".join(
            x
            for x in [
                r["model"],
                (
                    f"Ultra 赠额 · 请求 High · 分项领先 {r['advantage']:g} · 单次预算 ${r['envelope_usd']} · wallet 须确认"
                )
                if r.get("confirmation_required")
                else ("Vela " + r["account"] + " · 请求 High · 钱包回退未排除")
                if r["client"] == "vela"
                else r["effort"],
                r.get("role", scope),
                r["pool"] if r["client"] == "omp" else "",
            ]
            if x
        )

    suffix = (
        f" · 偏好 {plan['preference']:.1f}%"
        if plan["preference"] is not None
        else f" · 本地 {plan['local']:.1f}"
    )
    delta = plan["parts"][0].get("experience_delta", 0)
    if delta and plan["preference"] is None:
        suffix += f"（实绩调整 {delta:+.1f}）"
    primary = plan["parts"][0]
    if primary["effort"] == "persistent":
        basis = "实耗校准" if primary.get("budget_basis") == "task_history" else "暂估"
        suffix += f" · 多轮验证，{basis}周预算 {primary['week_estimate_pp']:g} 个百分点"
    return " → ".join(part(r) for r in plan["parts"]) + suffix


def comparison(row, compact=False):
    h = row.get("hybrid")
    if not h:
        return ""
    plans = {p["id"]: p for p in h["plans"]}
    first = plans.get(h.get("first"))
    alt = plans.get(h.get("alternate"))
    result = option_text(first) if first else "暂不推荐"
    if first and first["parts"][-1]["scope"] == "key":
        result += "（后续待定）"
    text = "混合 · " + result + " · " + h["source"]
    if first and first.get("preference") is not None:
        highest = max(p["preference"] for p in plans.values())
        if highest > first["preference"]:
            text += f"　按额度分档优先，其他档最高偏好 {highest:.1f}%"
    if not compact:
        if first:
            text += "　跨池备选 " + (option_text(alt) if alt else "无")
        for lost, ident in h.get("solo_after_loss", {}).items():
            if ident in plans:
                text += f"　{lost} 不可用时复核单独接手 · " + option_text(plans[ident])
        if h.get("bounded") in plans:
            text += "　同池短任务备选 " + option_text(plans[h["bounded"]])
        blocked = h.get("snapshot", {}).get("blocked", {}).get("persistent")
        if blocked:
            text += "　Persistent 未入选 · " + blocked
        if h.get("reason"):
            text += "　" + h["reason"]
    comparison_rows = row.get("budget_comparison", [])
    if comparison_rows:
        text += "　" + budget_text(comparison_rows, compact)
    if row.get("gemini_comparison"):
        text += "　Gemini 原预算 / 对照（百分点） " + " · ".join(
            gemini_label(k) + " " + gemini_values(v)
            for k, v in row["gemini_comparison"].items()
        )
    return text


def journal_text(data):
    if data.get("history_error"):
        return "路由历史更新失败，旧快照可能已过期"
    stats = data.get("routing_stats")
    if not stats:
        return ""
    n = stats["origin"]
    return f"路由历史 · 最近 {stats['total']} 条 · 主动查询 {n.get('request', 0)} · 旧版首页记录 {n.get('panel', 0)} · 详情见「额度详情 → 路由历史」"


def history_text(data):
    try:
        return _history_text(data)
    except (
        ValueError,
        KeyError,
        AttributeError,
        IndexError,
        OSError,
        TypeError,
        OverflowError,
    ):
        return "历史对照暂不可用"


def _history_text(data):
    h = data.get("history", {})
    if not h.get("count"):
        return ""
    msg = f"最近 {h['count']} 次主动对照 · D1.3 有效回包 {h['scored']} 次"
    if h["comparable"]:
        msg += (
            f" · 整单首选客户端一致 {h['agree']}/{h['comparable']}（尚未验证任务结果）"
        )
    last = h.get("last")
    if last:
        chosen = " → ".join(r[1] for r in last["hybrid"]) or "等待"
        msg += f"　历史评分 {clock(last['at'])} · {KINDS[last['kind']][0]} · 原推荐 {name(last['baseline'])} · D1.3 {chosen}"
        if last.get("preference") is not None:
            msg += f"（偏好 {last['preference']:.1f}%）"
    return msg


def outcome_table(data):
    parts = []
    for r in data.get("outcomes", {}).get("groups", []):
        known = r["attempts_known"]
        first = f"{r['first_pass']}/{known}" if known else "—"
        label = " · ".join(
            filter(
                None,
                [
                    KINDS[r["kind"]][0],
                    r["size"],
                    r["focus"],
                    r["model"],
                    r["effort"],
                    r["pool"],
                ],
            )
        )
        status = "校准中" if r["n"] >= 3 else "积累样本"

        def metric(key, r=r):
            return f"{r[key]:g}（{r[key + '_n']}）" if key in r else "—"

        parts.append(f"""<section><div>{escape(label)}<small>{status}</small></div>
        <div>通过 {r["passed"]}/{r["n"]} · 首次 {first}<small>返工次数 {metric("reworks")}</small></div>
        <div>用时 {metric("seconds")} 秒<small>周用量 {metric("week_pp")} · 短窗 {metric("short_pp")} 个百分点 · 观测 tokens {metric("tokens_observed")}</small></div></section>""")
    return (
        "<h2>按任务和实际模型查看反馈</h2><small>每组最近 30 条。返工取中位数。耗时和用量按通过验收的样本取中位数，括号内为样本数。未核实秒数时采用在办时长。</small>"
        + "".join(parts)
        if parts
        else ""
    )


def attention_table(data, limit=12):
    rows = []
    for r in data.get("attention", [])[:limit]:
        metered = f" · 已观测 {r['tokens']:,} tokens" if r["tokens"] is not None else ""
        who = " ".join(filter(None, [r["model"], r["effort"]]))
        rows.append(
            f"<div><b>{escape(r['task'])} · 第 {r['round']} 轮</b>　{escape(who)} · {r['seconds']} 秒{metered}<small>待确认　{escape('、'.join(r['fields']))}</small></div>"
        )
    return (
        "<details><summary>待确认的实绩 · "
        + str(data["outcomes"]["needs_confirmation"])
        + " 轮</summary>"
        + "".join(rows)
        + "<small>查看详情　agentos feedback 项目名 任务名 --round 轮次　·　未知用量可略过</small></details>"
        if rows
        else ""
    )


def budget_text(entries, compact=False):
    def show(x):
        n = x["shadow_pp"]
        val = (
            f"{n:g}"
            if n is not None
            else (f"积累中 {x['samples']}/3" if x["samples"] < 3 else "待校准")
        )
        return f"{x['effort']} {x['baseline_pp']:g} / {val}"

    return "原预算 / 对照估算（周百分点） " + " · ".join(show(x) for x in entries)


def meter_text(data):
    m = data.get("codex_meter")
    if not m:
        return ""
    if m.get("error"):
        return "Codex 计量对照暂不可用，原推荐继续"
    n = m["completed"]
    phase = "待复核" if n >= 2 else ("观察中" if m["window"].get("full") else "预热")
    count = sum(v["events"] for v in m["levels"].values())
    shared = sum(v["events"] for v in m["shared"].values())
    return f"Codex 预算对照 · {phase} {n}/2 周期 · 含历史 {count:,} 条计量，未分摊 {shared:,} 条 · 已核实对照 {m['confirmed']['n']} 项 · 不改变推荐"


def meter_table(data):
    m = data.get("codex_meter")
    if not m:
        return ""
    heading = f"<h2>Codex 分档计量</h2><small>{escape(meter_text(data))}</small>"
    if m.get("error"):
        return heading
    sections = []
    current = (
        m["meter_by_cycle"].get(str(m["window"].get("reset")), {}).get("levels", {})
    )
    for e in ("medium", "high", "xhigh", "max", "persistent", "unknown"):
        v = m["levels"].get(e)
        if not v and e != "unknown":
            sections.append(
                f"<section><div>{e}</div><small>等待实测样本</small></section>"
            )
        if v:
            this_week = current.get(e, {}).get("total")
            count = (
                f"本周已记录 {this_week:,} tokens"
                if this_week is not None
                else "本周无可归窗记录"
            )
            sections.append(f"""<section><div>{e}<small>{count}</small><small>累计 {v["events"]:,} 条 · 共享 {m["shared"].get(e, {}).get("events", 0):,} 条</small></div>
            <div>非缓存输入 {v["new"]:,}<small>缓存输入 {v["cached"]:,}</small></div>
            <div>输出 {v["output"]:,}<small>含推理 {v["reasoning"]:,} · 速度未知 {v["unknown_speed"]:,} 条</small></div></section>""")

    def error_text(label, s):
        return f"{label} {s['n']} 项" + (
            f" · 平均绝对误差（原 / 新） {s['baseline_mae']:g} / {s['shadow_mae']:g} 个百分点 · 低估 {s['baseline_under']} / {s['shadow_under']} 次"
            if s["n"]
            else ""
        )

    basis = (
        "已核实用量" if m["factor_basis"] == "verified" else "历史账户变化，仅作近似"
    )
    return (
        heading
        + "".join(sections)
        + f"""<small>分项含历史记录 · 下一次周重置 {clock(m["window"].get("reset"))} · 校准依据 {basis}（{m["calibration_n"]} 项） · 已记录事前预算 {m["frozen"]} 项</small>
    <small>{error_text("独立核实", m["confirmed"])}　{error_text("窗口观察", m["observational"])} · 估计不等于账单，期满不会自动切换。</small>"""
    )


def gemini_label(k):
    return (
        k.replace("gemini-4-neon/", "Neon ")
        .replace("gemini-helium/", "Helium ")
        .replace("unknown", "未分档")
        .replace("xhigh", "XHigh")
    )


def gemini_values(v):
    def fmt(x):
        new = x["shadow_pp"]
        return f"{x['baseline_pp']:g} / " + (
            f"{new:g}" if new is not None else "待采样"
        )

    return "周 " + fmt(v["week"]) + "，5h " + fmt(v["short"])


def gemini_text(data):
    m = data.get("gemini_meter")
    if not m:
        return ""
    if m.get("error"):
        return "Gemini 计量暂不可用 · 原推荐继续"
    phase = (
        "待复核"
        if m["completed"] >= 2
        else ("观察中" if m["week"].get("full") else "预热")
    )
    return f"Gemini 双窗口对照 · {phase} {m['completed']}/2 周 · {m['tasks']} 项任务 · {m['partial']} 项分项不完整 · 仅观察"


def gemini_table(data):
    m = data.get("gemini_meter")
    if not m:
        return ""
    heading = f"<h2>Gemini 分档计量</h2><small>{escape(gemini_text(data))}</small>"
    if m.get("error"):
        return heading
    rows = []

    def val(v, k):
        return f"{v[k]:,}" if k in v else "—"

    hist = m.get("swarm_history")
    if hist:
        detail = (
            f" · 未通过 {hist['failed']} · 待确认 {hist['pending']}</small><small>一次通过 {hist['first_pass']} · 外部修正 {hist['external_reworks']} 次"
            if "external_reworks" in hist
            else ""
        )
        rows.append(f"""<section><div>历史协作任务 {hist["runs"]} 项<small>成功返回 {hist["completed"]} · 已验收通过 {hist["accepted"]}{detail}</small></div>
        <div>主会话 {hist["parent_tokens"]:,} tokens<small>每组按一项任务学习</small></div>
        <div>协作会话 {hist["children"]} 个<small>单列 {hist["child_tokens"]:,} tokens · 不分摊额度</small></div></section>""")
    for k, v in m["levels"].items():
        rows.append(f"""<section><div>{escape(gemini_label(k))}<small>{v.get("calls", 0)} 次调用</small></div>
        <div>累计 token {val(v, "tokens")}<small>输入 {val(v, "input")} · 输出 {val(v, "output")}</small></div>
        <div>已核实周用量 {val(v, "week_verified_pp")}<small>已核实 5h 用量 {val(v, "short_verified_pp")} · 单位为百分点</small></div></section>""")

    def delta(r):
        if not r["n"]:
            return "待采样"
        return f"{r['n']} 项 · 误差 {r['baseline_mae']:g} / {r['shadow_mae']:g} · 低估 {r['baseline_under']} / {r['shadow_under']} 次"

    for name, label in (("week", "周额度"), ("short", "5 小时额度")):
        d = m["errors"][name]
        rows.append(f"""<section><div>{label}<small>{clock(m[name].get("reset"))} 重置</small></div>
        <div>独立核实<small>{delta(d["verified"])}</small></div><div>窗口观察<small>{delta(d["window"])}</small></div></section>""")
    shared = sum(x.get("calls", 0) for x in m["shared"].get("levels", {}).values())
    return (
        heading
        + f"""<small>两款模型共享额度 · 已锁定 {m["frozen"]} 项事前预算 · {shared} 次调用未分摊 · 缺失用量显示为 —</small>"""
        + "".join(rows)
        + "<small>误差为平均绝对误差（原预算 / 对照，百分点）。窗口变化不能证明单项扣费。两周后只复核，不自动替换。</small>"
    )
