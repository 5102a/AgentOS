"""Private, read-only homepage frame. The parent receives only size and revision."""

import base64
import hashlib
from datetime import datetime
from html import escape

from display import (
    attention_table,
    card,
    comparison,
    gemini_text,
    history_text,
    journal_text,
    meter_text,
    name,
    valid_until,
)
from fleet import LABEL, table
from outcomes import describe as outcomes_text
from plan_only import notice
from policy import LABELS

STYLE = """
*{box-sizing:border-box}
body{margin:0;color:#192731;font:14px/1.5 -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
small{color:#5c6b76;font-size:12px;display:block}h2{font-size:16px;margin:0}
header,.row,.head{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:5px 12px}
header{padding-bottom:12px}header b,.good,.pick{color:#006d61}
.grid,.types{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px}
article{background:#f6f8fa;border-radius:9px;padding:11px 13px}
article strong{display:block;margin:6px 0;font-size:15px}
article span,.head span{font-size:12px}meter{display:block;width:100%;margin:0 0 5px;height:10px}
meter::-webkit-meter-optimum-value{background:#148274}
.head{margin:14px 0 6px}.head span,.note,.warn{color:#93520e}
.task{display:grid;grid-template-columns:1.2fr 1fr 1.7fr;gap:5px 16px;border-top:1px solid #dfe5e7;padding:8px 0;align-items:center}
.types{border-top:1px solid #dfe5e7;padding-top:10px}.types b{font-weight:600}
.types div{border-left:3px solid #c4e4dc;padding-left:9px}
.stale .task,.stale .types{display:none}
@media(max-width:1000px){.grid,.types{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:660px){.task{grid-template-columns:1fr 1fr}.task>div:last-child{grid-column:1/-1}}
@media(max-width:450px){.grid,.types,.task{grid-template-columns:1fr}}
"""

SCRIPT = """
const root=document.body, statusLine=document.getElementById('fresh');
function tick(){
 const now=Date.now()/1000;
 for(const el of document.querySelectorAll('[data-end]')){
  if(+el.dataset.end && now>=+el.dataset.end){el.textContent='已过期';el.className='warn'}
 }
 if(now>=+root.dataset.limit || now<+root.dataset.at){
  root.classList.add('stale');
  statusLine.textContent='快照已过期，等待更新后再推荐';
  statusLine.className='warn';
 }
}
function size(){
 if(parent!==window) parent.postMessage({quotaPanel:1,rev:root.dataset.rev,height:Math.ceil(root.getBoundingClientRect().height)},'*');
}
tick();setInterval(tick,2000);
new ResizeObserver(size).observe(root);size();
"""


def digest(script):
    return base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()


def pick(plan):
    first = plan["recommendation"]
    if not first:
        return "暂不推荐"
    return name(first) + (
        " · " + LABEL[plan["opendesign_slot"]]
        if first == "omp" and plan.get("opendesign_slot")
        else ""
    )


def task(plan):
    current = name(plan["current"]) if plan.get("current") else "未指定"
    other = name(plan["alternate"])
    reason = plan["reasons"].get(plan["recommendation"], {}).get("reason", "")
    note = " · ".join(plan["blockers"])
    title = escape(plan["project"] + " / " + plan["task"])
    return f"""<div class="task">
<div><b>{title}</b><small>{escape(plan["label"])} · 当前 {current}</small></div>
<div><small>原推荐</small><b class="pick">{pick(plan)}</b><small>备选 {other}</small></div>
<div><b class="pick">{escape(comparison(plan))}</b><small>{escape(reason)}</small><small class="note">{escape(note)}</small></div></div>"""


def panel(data, plans, examples):
    q = data["quota"]
    when = datetime.fromtimestamp(data["at"]).strftime("%m-%d %H:%M:%S")
    mode = "自动刷新已暂停" if data["paused"] else "自动刷新"
    cards = "".join(card(k, q.get(k, {})) for k in LABELS if k != "third")
    types = "".join(
        f'<div><small>{escape(p["label"])}</small><b class="pick">原推荐 · {pick(p)}</b><small>{escape(comparison(p, True))}</small></div>'
        for p in examples
    )
    rows = "".join(map(task, plans)) or "<small>暂无进行中任务</small>"
    message = "客户端登记读取失败，已暂停推荐" if data["inventory_error"] else ""
    if data["inventory_error"]:
        rows = types = ""
    note = "OpenRouter 仅供专用判断"
    content = f"""<header><h2>额度监控</h2><small><b>{mode}</b>　{when} 更新</small></header>
<div class="grid">{cards}</div>
<small class="note" style="margin-top:9px">{escape(notice(data.get("opendesign_policy")))}</small>
{table(data)}
<div class="head"><h2>调度推荐 · {len(plans)} 项进行中</h2><span id="fresh">{message}</span><small>仅推荐，不自动派单</small></div>
{rows}<div class="types">{types}</div>
<small style="margin-top:8px">{escape(journal_text(data))}</small>
<small>{escape(history_text(data))}</small>
<small>{escape(outcomes_text(data.get("outcomes")))}</small>{attention_table(data, 3)}
<small>{escape(meter_text(data))}</small>
<small>{escape(gemini_text(data))}</small>
<small style="margin-top:8px">混合路由对照 · 本地分与模型偏好分开显示，偏好不代表成功率 · 自动刷新不调用评分模型 · {note}</small>"""
    limit = valid_until(data)
    revision = digest(f"{limit}:{content}:{STYLE}:{SCRIPT}")
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-{digest(SCRIPT)}'; base-uri 'none'; form-action 'none'">
<title>额度监控与调度推荐</title><style>{STYLE}</style>
<body data-rev="{revision}" data-at="{data["at"]}" data-limit="{limit}">{content}<script>{SCRIPT}</script></body></html>"""
