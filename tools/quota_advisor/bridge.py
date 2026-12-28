"""Build a minimal, reversible patch for the operator's Python workbench.

This function never installs files. Refuse unknown versions instead of guessing.
"""

import base64
import hashlib
import re
from pathlib import Path

CLI = """    if args and args[0] in ('quota','recommend','feedback'):
        tool=Path(__file__).with_name('quota-advisor')/'main.py'
        os.execv(sys.executable,[sys.executable,'-I','-B',str(tool),*args])
"""
OPTIONS = """    cmds.add_parser('feedback',help='登记任务验收、返工与实耗')
    cmds.add_parser('quota',help='查看额度及用量窗口，使用 quota --help 查询')
    cmds.add_parser('recommend',help='按项目任务或类型给出建议，不执行任务')
"""
REFRESH = """    if op in ('start','update','status','release'):
        try:
            advisor=Path(__file__).with_name('quota-advisor')
            if (advisor/'main.py').is_file() and not (advisor/'paused').exists():
                sp.Popen([sys.executable,'-I','-B',str(advisor/'main.py'),'quota','--event'],
                         cwd=advisor,stdin=sp.DEVNULL,stdout=sp.DEVNULL,stderr=sp.DEVNULL,
                         close_fds=True,start_new_session=True)
        except (OSError,sp.SubprocessError):
            pass
"""
LINK = '<a class="btn" href="./额度与推荐.html">额度详情</a>'


HOME = """<section id="quota-home" class="card" aria-label="额度监控与调度推荐"><small>正在读取额度与调度建议…</small></section>"""
CSS = """
#quota-home{padding:16px 19px;position:relative;margin:0 0 16px}
#quota-home iframe{display:block;border:0;width:100%}
#quota-home .checking{position:absolute;visibility:hidden;height:1px;pointer-events:none;left:19px;top:0;width:calc(100% - 38px)}
"""


def integrate(text):
    script = Path(__file__).with_name("home.js").read_text(encoding="utf-8")
    for marker, replacement in (
        ("</style></head>", CSS + "</style></head>"),
        (
            "+'<div class=\"split\">'+stack([agents()",
            "+'" + HOME + '<div class="split">\'+stack([agents()',
        ),
        ("$('#view').innerHTML=h", "$('#view').innerHTML=h;checkQuota()"),
        ("function home(){", script + "\nfunction home(){"),
        ("按需生成 · 无后台同步", "本机快照 · 额度自动更新"),
        ("快照不自动更新。", "额度和调度建议自动更新，其他信息按需刷新。"),
        (
            "<p>双击「文稿",
            "<p>首页每 10 秒检查额度与推荐。后台约每 90 秒检查服务额度，关闭页面后仍运行。可用 agentos quota --pause 暂停，使用 agentos quota --resume 恢复。</p><p>其他快照请双击「文稿",
        ),
    ):
        if text.count(marker) != 1:
            raise ValueError("unsupported home template")
        text = text.replace(marker, replacement)
    scripts = re.findall(r"<script>(.*?)</script>", text, re.DOTALL)
    if len(scripts) != 1:
        raise ValueError("unsupported inline script")
    digest = base64.b64encode(hashlib.sha256(scripts[0].encode()).digest()).decode()
    text, n = re.subn(
        r"script-src 'sha256-[a-zA-Z0-9+/=]+';",
        f"script-src 'sha256-{digest}'; frame-src file:;",
        text,
    )
    if n != 1:
        raise ValueError("unsupported page policy")
    return text


def patch(text):
    for marker, insert in (
        ("    if args and args[0]=='runtime':", CLI),
        ("    ac_args(cmds)\n", OPTIONS),
        ('<button class="btn" data-act="refresh">', LINK),
    ):
        if text.count(marker) != 1 or insert in text:
            raise ValueError("incompatible workbench")
        text = text.replace(marker, insert + marker)
    end = "        if op=='status':print(desk.base/'工作台.html')\n    return 0"
    if text.count(end) != 1:
        raise ValueError("missing post-render hook")
    text = text.replace(
        end, end.removesuffix("    return 0") + REFRESH + "    return 0"
    )
    text = add_route(add_observation(integrate(text)))
    compile(text, "workbench", "exec")
    return text


_OBSERVE = """
def _observe_work(function,*args):
    # Fail open for the underlying operation and closed for learning.
    try:
        import runpy
        folder=Path(__file__).with_name('quota-advisor')
        if not (folder/'receipts.py').is_file() or (folder/'paused').exists():return None
        if function.startswith('suite') and not (folder/'acceptance.json').is_file():return None
        if str(folder) not in sys.path:sys.path.insert(0,str(folder))
        return runpy.run_path(str(folder/'receipts.py'))[function](folder,*args)
    except Exception:
        return None

"""
_TASK_MARKER = """        if op in ('start','update'):
            try:
                from datetime import datetime as _clock
                item=desk.one(a.name,a.task)
                _observe_work('marker',a.name,a.task,item.get('agent'),getattr(a,'check',None),item['state']=='active',int(_clock.fromisoformat(item['updated']).timestamp()))
            except Exception:
                pass
"""
_BUILD = "            return sp.run(argv,cwd=cwd,env=env,pass_fds=[x.fileno() for x in handles]).returncode"


def add_observation(text):
    target = "        print(desk.render(deep=op=='status'))"
    if _OBSERVE in text or any(
        text.count(k) != 1 for k in (target, _BUILD, "class Desk:")
    ):
        raise ValueError("unexpected workbench version")
    text = text.replace("class Desk:", _OBSERVE + "class Desk:").replace(
        target, _TASK_MARKER + target
    )
    text = text.replace(
        _BUILD,
        """            ticket=_observe_work('suite_start',name,key,cwd,argv)
            status=sp.run(argv,cwd=cwd,env=env,pass_fds=[x.fileno() for x in handles]).returncode
            if ticket:_observe_work('suite_end',ticket,cwd,status)
            return status""",
    )
    compile(text, "workbench", "exec")
    return text


def add_route(text):
    """Patch only the existing operator passthrough and top-level help."""
    marker = "    if args and args[0] in ('quota','recommend','feedback'):"
    option = (
        "    cmds.add_parser('recommend',help='按项目任务或类型给出建议，不执行任务')"
    )
    if (
        text.count(marker) != 1
        or text.count(option) != 1
        or "cmds.add_parser('route'" in text
    ):
        raise ValueError("unsupported route adapter")
    result = text.replace(marker, marker.replace("'recommend'", "'route'")).replace(
        option,
        "    cmds.add_parser('route',help='按需查询模型、思考强度、备选、组合及历史，只推荐不派单')",
    )
    compile(result, "workbench", "exec")
    return result
