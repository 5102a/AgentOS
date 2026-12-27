"""Build a minimal, reversible patch for the operator's Python workbench.

This function never installs files. Refuse unknown versions instead of guessing.
"""

CLI = """    if args and args[0] in ('quota','recommend'):
        tool=Path(__file__).with_name('quota-advisor')/'main.py'
        os.execv(sys.executable,[sys.executable,'-I','-B',str(tool),*args])
"""
OPTIONS = """    cmds.add_parser('quota',help='查看额度及用量窗口，使用 quota --help 查询')
    cmds.add_parser('recommend',help='按项目任务或类型给出建议，不执行任务')
"""
REFRESH = """    if op in ('start','update','status','release'):
        try:
            advisor=Path(__file__).with_name('quota-advisor')
            if (advisor/'main.py').is_file() and not (advisor/'paused').exists():
                sp.Popen([sys.executable,'-I','-B',str(advisor/'main.py'),'quota'],
                         cwd=advisor,stdin=sp.DEVNULL,stdout=sp.DEVNULL,stderr=sp.DEVNULL,
                         close_fds=True,start_new_session=True)
        except (OSError,sp.SubprocessError):
            pass
"""
LINK = '<a class="btn" href="./额度与推荐.html">额度与推荐</a>'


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
    compile(text, "workbench", "exec")
    return text
