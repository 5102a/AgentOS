"""Local history page. Escape all data, including inactive candidate labels."""

import base64
import hashlib
from html import escape

import planning
from hybrid import POLICY_LABEL
from policy import KINDS
from route_log import MODES, ORIGINS, STATUS, members, selected, stamp
from selection import STRATEGIES

STYLE = """
#filters{display:flex;flex-wrap:wrap;gap:10px;margin:18px 0 12px}
label{display:grid;font-size:13px;gap:3px;flex:1;min-width:min(135px,100%)}
input,button,select{font:inherit;background:white;border:1px solid #b5c9c4;border-radius:7px;padding:8px;color:inherit;min-width:0;max-width:100%}
button{align-self:end;cursor:pointer;font-size:13px}
#counts{margin-top:16px;font-size:16px;font-weight:600}
#models{margin:8px 0 14px;overflow-wrap:anywhere}
details{background:white;border-bottom:1px solid #d9e2df;overflow-wrap:anywhere}
summary{padding:13px;display:grid;grid-template-columns:1.1fr 1.5fr 2.5fr 1.2fr;align-items:center;gap:12px}
summary:hover,details[open] summary{background:#e5f3eb}
summary b:before{content:"▸  "}details[open] summary b:before{content:"▾  "}
.inner{padding:8px 18px 18px}
.inner h3{font-size:14px;margin:14px 0 6px}
.inner p{padding:4px 0}
.candidate{border-top:1px solid #e4ebe8;padding:8px 0}
[hidden]{display:none!important}
@media(max-width:720px){summary{grid-template-columns:1fr 1fr;gap:6px}summary div:nth-child(3),summary div:last-child{grid-column:1/-1}}
"""
SCRIPT = """
const form=document.getElementById('filters'), rows=Array.from(document.querySelectorAll('details'));
function update(){
 const f=Object.fromEntries(new FormData(form)), tally=new Map(), rounds=new Map(), ms=[];
 let changes=0,comparable=0,n=0,d1=0,partial=0,wait=0,teams=0,trial=0,cache=0;
 for(const node of rows){
   const d=node.dataset,models=d.models.split('|').filter(Boolean);
   node.hidden=Object.entries(f).some(([k,v])=>v && (k==='model'?!models.includes(v):
    k==='days'?(!+d.at||+d.at<Date.now()/1000-Number(v)*86400):
    k==='q'?!node.textContent.toLowerCase().includes(v.toLowerCase().trim()):d[k]!==v));
   if(node.hidden)continue;
   if(d.diff){comparable++;changes+=Number(d.diff==='different')} n++;d1+=Number(d.judge==='D1.3 Ultra');cache+=Number(d.judge.includes('缓存'));
   partial+=Number(d.status==='partial');wait+=Number(d.status==='wait');teams+=Number(d.team);trial+=Number(d.status==='comparison');
   if(d.ms)ms.push(Number(d.ms));
   if(d.round)rounds.set(d.round,d.result);
   for(const model of models)tally.set(model,(tally.get(model)||0)+1);
 }
 ms.sort((a,b)=>a-b);
 const mid=Math.floor(ms.length/2), med=ms.length?Math.round((ms[mid]+ms[(ms.length-1)>>1])/2)+' ms':'未知';
 const accepted=[...rounds.values()].filter(v=>v==='pass').length,known=[...rounds.values()].filter(v=>v==='pass'||v==='fail').length;
 document.getElementById('counts').textContent=n?[
  '共 '+n+' 条','已推荐 '+(n-partial-wait-trial),'部分满足 '+partial,'等待 '+wait,'仅对照 '+trial,'协作 '+teams
 ].join('　'):'没有符合条件的记录，请调整筛选';
 document.getElementById('performance').textContent='D1.3 有效回包 '+d1+' 次 · 评分缓存 '+cache+' 次 · 本地与 D1.3 最高分不同 '+(comparable?changes+'/'+comparable:'暂无可比记录')+' · 已知路由耗时中位数 '+med+'（'+ms.length+' 条） · 关联轮次 '+rounds.size+' · 已知验收通过 '+(known?accepted+'/'+known:'暂无结果');
 document.getElementById('models').textContent='模型入选次数　'+([...tally].sort((a,b)=>b[1]-a[1]).map(([m,v])=>m+' × '+v).join('　')||'—');
}
form.addEventListener('input',update);form.addEventListener('change',update);
form.addEventListener('submit',e=>e.preventDefault());form.addEventListener('reset',()=>setTimeout(update,0));update();
"""


def esc(v):
    return escape(str(v))


def label(p):
    return " → ".join(
        " ".join(
            filter(
                None,
                (
                    r["model"],
                    "Vela " + r["account"] + " 请求 High"
                    if r.get("client") == "vela"
                    else r.get("effort"),
                    r.get("role")
                    or {"key": "关键判断", "implementation": "实现与验证"}.get(
                        r.get("scope")
                    ),
                ),
            )
        )
        for r in p["parts"]
    )


def windows(d):
    return " · ".join(
        f"{title} {d[k]}%" + ("，重置 " + stamp(d[reset]) if d.get(reset) else "")
        for k, reset, title in (
            ("week", "reset", "周余"),
            ("short", "short_reset", "短窗余"),
        )
        if d.get(k) is not None
    )


def candidate(p, row):
    ident = p["id"]
    status = (
        "入选"
        if ident in row["selected"]
        else "备选"
        if ident == row.get("alternate")
        else "候选"
    )
    lines = [
        status + " " + ident,
        POLICY_LABEL.get(p.get("band")),
        row.get("proposed_axes", {}).get(ident),
    ]
    for k, title, suffix in (("local", "本地", ""), ("preference", "D1.3 偏好", "%")):
        if p.get(k) is not None:
            lines.append(f"{title} {p[k]}{suffix}")
    for member in p["parts"]:
        if member.get("confirmation_required"):
            lines.append(
                f"赠额 · 仅一次 · 规划 ${member['envelope_usd']} · 分项领先 {member['advantage']} · wallet 须确认"
            )
        elif member.get("client") == "vela":
            lines.append("仅推荐 · 钱包回退未排除")
        if member.get("fit") is not None:
            lines.append(f"{member['model']} 匹配 {member['fit']}")
        for field, caption in (
            ("week_estimate_pp", "预计周用量"),
            ("short_estimate_pp", "预计短窗用量"),
        ):
            if member.get(field) is not None:
                lines.append(f"{caption} {member[field]} 个百分点")
        note = windows(member.get("projected", {}))
        if note:
            lines.append(member.get("pool", "") + " 预计" + note)
    return f'<div class="candidate">{esc(label(p))}<small>{esc(" · ".join(filter(None, lines)))}</small></div>'


def entry(row):
    picks = selected(row)
    choice = " / ".join(label(p) for p in picks)
    actual = row.get("actual", {})
    kind = KINDS.get(row["kind"], ["未知"])[0]
    name = MODES[row["mode"]]
    strategy = row.get("strategy", "")
    src = ORIGINS[row["origin"]]
    state = STATUS[row["status"]]
    judge = row.get("judge", "未知")
    comp = row.get("comparison", {})
    attrs = {
        "diff": ("different" if comp["different"] else "same") if comp else "",
        "origin": row["origin"],
        "kind": row["kind"],
        "mode": row["mode"],
        "strategy": strategy,
        "status": row["status"],
        "judge": judge,
        "at": row.get("at") or 0,
        "ms": row.get("duration_ms"),
        "team": int(any(len(p["parts"]) > 1 for p in picks)),
        "models": "|".join(x["model"] for x in members(row)),
        "result": actual.get("result"),
        "round": f"{row['task_ref']}/{actual['round']}" if actual else "",
    }
    attr = " ".join(
        f'data-{k}="{esc(v if v is not None else "")}"' for k, v in attrs.items()
    )
    tags = " · ".join(
        filter(
            None,
            [
                row.get("size"),
                row.get("priority"),
                *row.get("tags", []),
                *row.get("axes", []),
            ],
        )
    )
    channel = "候选生成 " + row.get("generator", "未记录") + " · 评分 " + judge
    if comp:
        channel += f" · 本地最高 {comp['local']} / D1.3 最高 {comp['preference']}"
    if row.get("wait") is not None:
        channel += f" · 等待偏好 {row['wait']}%"
    if row.get("duration_ms") is not None:
        channel += f" · 路由耗时 {row['duration_ms']} ms"
    if row.get("count"):
        channel += f" · 请求 {row['count']} · 原准入缺口 {row.get('shortfall', 0)}"
    if row.get("panel"):
        counts = row["panel"]
        channel += f" · 原项目初评 {counts['initial_count']}/{counts['initial_target']} 席 · {counts.get('initial_vendor_count', counts['initial_count'])} 家 · 另留终评缺 {counts['final_shortfall']} · 规划并发 {counts['planned_parallel']} · 已核验可执行 {counts['verified_parallel']}"
    if row.get("baseline"):
        channel += " · 原推荐 " + row["baseline"]
    if row.get("alternate"):
        channel += " · 备选 " + row["alternate"]
    if row.get("task_ref"):
        channel += " · 任务 " + row["task_ref"]
    note = " · ".join(
        filter(None, [row.get("reason"), row.get("generation_note"), row.get("note")])
    )
    advice = planning.lines(row.get("planning"))
    if advice:
        note += " · " + " · ".join(advice)
        if not choice:
            choice = "规划 · " + " / ".join(
                r["model"]
                for r in row["planning"]["ranked"] or row["planning"]["alternatives"]
            )
    quota = "　".join(
        k + " " + (windows(d) or d.get("state", "未知"))
        for k, d in row.get("quota", {}).items()
    )
    blocked = "　".join(k + " " + str(v) for k, v in row.get("blocked", {}).items())
    evidence = "无可核实的对应轮次"
    if actual:
        fields = {
            "round": "轮次",
            "model": "实际模型",
            "effort": "强度",
            "result": "验收",
            "reworks": "返工",
            "external_reworks": "外部修正",
            "seconds": "耗时（秒）",
            "active_seconds": "任务活跃时间（秒）",
            "week_pp": "周实耗（百分点）",
            "short_pp": "短窗实耗（百分点）",
        }
        evidence = " · ".join(f"{v} {actual.get(k, '未知')}" for k, v in fields.items())
    return f"""<details {attr}><summary><div><b>#{row["id"]}　{esc(src)}</b><small>{stamp(row.get("at"))}</small></div>
<div>{esc(kind)} · {esc(name)}<small>{esc(STRATEGIES.get(strategy, ""))} {esc(tags)}</small></div>
<div>{esc(choice or state)}</div><div>{esc(state)}<small>{esc(judge)}</small></div></summary>
<div class="inner"><p>{esc(channel)}</p><p class="note">{esc(note)}</p><small>{esc(quota)}</small>
<h3>候选与排序依据</h3>{"".join(candidate(p, row) for p in row["options"]) or "无合格候选"}
<small>{esc("排除原因　" + blocked if blocked else "")}</small>
<h3>同轮任务实绩</h3><small>{esc(evidence)}</small></div></details>"""


def dropdown(name, title, values):
    return (
        f'<label>{title}<select name="{name}"><option value="">全部</option>'
        + "".join(
            f'<option value="{esc(k)}">{esc(v)}</option>' for k, v in values.items()
        )
        + "</select></label>"
    )


def page(rows, style, now):
    models = sorted({m["model"] for row in rows for m in members(row)})
    controls = "".join(
        dropdown(*args)
        for args in [
            ("days", "时间", {"1": "近 24 小时", "7": "近 7 天", "30": "近 30 天"}),
            ("origin", "记录来源", ORIGINS),
            (
                "kind",
                "任务",
                {
                    k: v[0]
                    for k, v in KINDS.items()
                    if any(r["kind"] == k for r in rows)
                },
            ),
            ("mode", "请求形式", MODES),
            ("strategy", "策略", STRATEGIES),
            ("model", "入选模型", {x: x for x in models}),
            ("status", "结果", STATUS),
            ("diff", "最高分对比", {"different": "不同", "same": "相同"}),
        ]
    )
    digest = base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode()
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-{digest}'; base-uri 'none'; form-action 'none'">
<title>AgentOS · 路由历史</title><style>{style}{STYLE}</style>
<header><b>AgentOS　/　调度推荐</b><small>本地快照　{stamp(now)}　·　仅推荐</small></header>
<h1>路由历史</h1><small>最近 {len(rows)} 条 · 主动查询、首页变化和实验分开标记。按来源筛选后再比较。缺失数据保持未知。</small>
<form id="filters">{controls}<label>搜索记录<input name="q" type="search" placeholder="编号、任务标识、模型"></label><button type="reset">重置筛选</button></form>
<div id="counts" aria-live="polite"></div><small id="performance"></small><p id="models"></p>
<small>单击展开候选、额度与实绩。最高分对比仅纳入两侧分数完整且最高分唯一的多候选记录，不含等待项。一次推荐可含多名成员。相对偏好只在同次评分内可比。同一任务轮次只统计一次验收，无法推断是否采纳推荐。</small>
<hr>{"".join(entry(row) for row in rows) or "尚无记录"}
<footer>本地时间 · 页面展示生成时的快照，重新加载可查看更新。完整记录请用 <code>agentos route --history --json</code> 配合 <code>--limit</code> 查看。</footer>
<script>{SCRIPT}</script></html>"""
