# Agent 接入

[English](agent-onboarding.md) · [产品定位](../positioning.zh-CN.md) · [启动接管](launch-takeover.zh-CN.md) · [安全边界](../../SECURITY.md)

本文定义 Agent 接入的目标设计：AgentOS 如何用一套通用机制覆盖众多 CLI Agent。只写契约与边界，不写实现代码。当前实现差距仍以[现状差距](../positioning.zh-CN.md#现状差距)为准。

## 一种机制

任意 CLI Agent 都通过 `PATH` 前置 shim 接管。AgentOS 不按厂商写适配器，壳也不需要理解 Agent 内部：Agent 被视为不透明的进程树。启动契约见[启动接管](launch-takeover.zh-CN.md)。

覆盖只作用于经正常命令解析的启动。不触碰 Agent 的配置、提示词、钩子与工具。接入后的启动沿用[启动接管](launch-takeover.zh-CN.md)的默认策略：仅可写授权子目录；网络默认拒绝（A），需要联网的任务显式启用壳内 loopback 出口代理（C）。

## 流程

| 步骤 | 命令 | 作用 |
| --- | --- | --- |
| 发现 | `agentos scan` | L0 被动发现。读取 `PATH` 与标准安装位置，解析已安装的 Agent CLI 及其真实可执行路径。 |
| 接入 | `agentos cover <name>`、`agentos cover /abs/path/foo`、`agentos cover --all` | 把 shim 写到用户目录（如 `~/.agentos/shims/<name>`），记录解析到的原路径及其 SHA-256（或绑定给定可执行路径，见[发现与命名](#发现与命名)），并用受管标记块把 shim 目录放到 `PATH` 前。 |
| 使用 | `<name>` | 用户照常敲命令；正常解析命中 shim，在壳内启动 Agent。 |
| 还原 | `agentos restore <name>`、`agentos restore --all` | 移除该 Agent 的 shim 与接入记录，验证解析回到原路径、原可执行文件 SHA-256 未变、再次启动的进程与环境与接管前一致。共享标记块只在最后一项被还原或 `restore --all` 时移除。 |

用户 shell 启动文件中的受管标记块是唯一一处对既有用户配置的接触。该块有明确标记、幂等、可整块移除；逐 Agent 还原时，只要还有其它已覆盖 Agent，该块就保留。

### 逐 Agent 还原

`restore <name>` 只移除该 Agent 的 shim 与接入记录。只要还有其它已覆盖 Agent，共享 `PATH` 受管标记块就保留；仅当最后一项被还原或执行 `restore --all` 时才移除。仅当以下验证全部通过时才算还原成功：

- 命令解析回到原路径（按路径绑定时为绑定路径）。
- 原可执行文件 SHA-256 仍等于接入时记录的摘要。
- 再次启动产生与接管前一致的进程与环境（仅少了被移除的父进程层；共享标记块的 `PATH` 项在其它 Agent 仍被覆盖时保留，标记块移除后随之消失）。

### 显式 `run`

`agentos run <cmd...>` 不装 shim 也能把单次命令包进壳里，复用与 shim 入口相同的策略、profile 生成与 journal 路径。适合脚本、测试与一次性命令；`cover` 面向用户按名字反复调用的 Agent。

## 启动器机制

- 每次启动重新解析（仅按名称绑定）。按名称绑定时，启动器每次按名字在 `PATH` 中解析（跳过 shim 目录）找到真实可执行文件；自动适应 Homebrew/cask 升级与路径漂移，无需重新接入。按路径绑定则按绑定路径核对，失配即拒绝启动（见[发现与命名](#发现与命名)）。
- 传 argv0 与真实路径。启动器同时传真实可执行路径与原 argv0，使通过 `$0` 或 `process.argv[1]` 定位自身的 Agent 行为不变。
- I/O 直通。stdin、stdout、stderr 直接直通；TTY 保持为 TTY；不捕获、不缓冲。
- 信号与进程组。保留信号与进程组；终端信号送达 Agent 进程组；退出码与信号终止如实透传。
- 防嵌套重复包，fail-closed。壳内设置环境标记（如 `AGENTOS_SHELL`），但该标记只是线索，不是授权。只有在能核实调用方确实处在同一个受管进程树（例如沿父进程链证实是本次壳启动的后代，且标记中的本次收集/运行标识与该壳进程匹配）且当前有效策略适用时，shim 才复用已生效的约束、直接 `exec` 原程序。否则——无法核实、标识不匹配、来自上一次启动的残留、壳外已存在同名变量或变量被伪造——一律按正常受控启动包一层；不能包壳时拒绝启动。特别地，壳外预置同名变量时，正常命令解析命中的 shim 仍必须走正常受控启动，不得因该变量而脱壳。

覆盖形态一视同仁：原生二进制、带 shebang 的 shell 脚本、node/python 入口都走同一个 shim `exec`，由内核处理 shebang。

## PATH 顺序核对

部分工具或编排器会把自身目录插到 `PATH` 前，或子进程不继承更新后的 `PATH`。`cover` 之后，正常解析必须命中 shim。目标设计：`agentos cover --check` 对每个已覆盖名字报告当前 `PATH` 的解析结果，并标出排在 shim 目录之前、遮蔽它的目录。契约不变：只有解析命中 shim 才算覆盖。

## 发现与命名

`agentos scan` 是被动发现：查看 `PATH` 与标准安装位置，解析可执行路径，记录装了哪些 CLI；不读会话或日志正文。

`codex`、`claude`、`omp`、`agy`、`pi` 等已知名称只存在于一份小注册表中，用于识别与显示，不是适配器。未知 CLI 也可按名字或按可执行路径接入。两种接入语义的启动解析规则不同：

### 按名称接入

`agentos cover <name>` 绑定命令名。每次启动按该名字在 `PATH` 中解析（跳过 shim 目录），自动跟随 Homebrew/cask 升级与路径漂移。接入时记录的解析路径与 SHA-256 用于显示与还原校验。

### 按路径接入

`agentos cover /abs/path/foo` 把路径绑定到该可执行文件及其命令名。`cover` 时须校验：跳过 shim 目录后按命令名在 `PATH` 解析到的路径必须等于该路径，不一致则拒绝接入并说明原因。每次启动若解析结果不再等于绑定路径（例如被遮蔽、被移除，或被同名二进制替换），拒绝启动并提示改用显式 `agentos run /abs/path/foo ...` 或重新 cover，绝不静默换到别的二进制。`restore` 也按绑定路径核对：若绑定路径的可执行文件已不在，须如实报告不能还原到该路径。

## 验收

- 双 Agent 还原：`cover A`、`cover B`；`restore A`；新 shell 中 B 仍命中 shim、A 回到原路径；`restore B` 后共享标记块移除。
- 壳内嵌套调用：壳内再次调用已覆盖 Agent 不再二次包，只包一层并继承外层壳规则。
- 壳外预置同名标记或伪造标识：正常命令解析命中的 shim 仍被包壳（不能包壳时拒绝启动），绝不因该变量脱壳。
- 按路径绑定失配：按路径 `cover /A/foo` 后，把 A 从 `PATH` 移除或替换为同名 B；正常命令解析启动被拒且不执行 B；显式 `agentos run /A/foo ...` 仍可用。

## 不覆盖

以下情形只出现在发现列表（L0），不算覆盖：

| 情形 | 原因 |
| --- | --- |
| GUI 应用或 IDE 直接拉起 Agent（如 Claude Desktop、ChatGPT.app） | 不经 `PATH` 命令解析启动。 |
| 绝对路径调用 | 绕过 `PATH` shim。 |
| `cover` 之前已在运行的进程 | 启动已经发生。 |
| 非 `PATH` 入口 | 命令解析到不了。 |

## 非目标

| 不做 | 理由 |
| --- | --- |
| 按厂商逐个适配 | 启动接管与 Agent 无关，不需要 Agent 专属代码路径。 |
| 改 Agent 配置或提示词 | 违背定位边界；Agent 不应需要知道 AgentOS 存在。 |
| 要求 hook 或 MCP | L2/L3 保持可选；启动覆盖不需要 Agent 配合。 |
| 常驻 daemon | 无内存、生命周期或故障模式负担；无需轮询。 |
| 整机拦截 | 侵入性强，难以干净还原。 |
