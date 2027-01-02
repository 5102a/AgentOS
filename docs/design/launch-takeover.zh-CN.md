# 启动接管

[English](launch-takeover.md) · [产品定位](../positioning.zh-CN.md) · [Agent 接入](agent-onboarding.zh-CN.md) · [安全边界](../../SECURITY.md)

本文定义启动接管的目标设计：以轻量、非侵入方式落地定位文档中的「接入 = 覆写启动 + 可还原」。只写契约与边界，不写实现代码。当前实现差距仍以[现状差距](../positioning.zh-CN.md#现状差距)为准。

## 原则

- 只有一个入口命令：由 `PATH` shim 调用的 `agentos run`。无常驻 daemon、无常驻监听端口、无系统扩展、不轮询。
- 非侵入：不修改、不替换原可执行文件与其配置；不往 Agent 的配置或设置文件装 hook；不注入 prompt；不要求 Agent 支持任何协议或 MCP。L2/L3 保留为可选、默认不装。
- 逐 Agent 显式接入（`cover`），随时可移除（`restore`）。
- Fail-closed：所需宿主机沙箱后端缺失时，沿用现有 `require_backend` 行为拒绝启动（`backend_unavailable`），绝不回退为无约束启动。

## 机制

### `cover`

把 shim 写到用户目录（如 `~/.agentos/shims/<name>`），记录接入时解析到的原可执行文件路径及其 SHA-256，并用受管标记块把 shim 目录放到 `PATH` 前。只影响经正常命令解析的启动；不触碰原文件。

### `run`

`run` 是 shim 背后的唯一入口。它读取工作区授权与默认策略，生成沙箱 profile（复用现有 macOS `sandbox-exec` 与 Linux Landlock ABI 3+ 加 seccomp 后端），并在其下启动 Agent。

透明性契约：

- stdin、stdout、stderr 直通；TTY 保持为 TTY。
- 保留信号与进程组；终端信号照常送达 Agent 进程组。
- 透传退出码；信号终止如实报告。
- 启动器等待整棵进程树，不捕获、不缓冲 Agent I/O。

每个 `run` 在同一 run ID 下只有一份逻辑回执。启动 Agent 前先持久化开始事件（`started`），正常结束或信号退出时在同一 run ID 下追加恰好一个终态事件（`exited` 或 `signaled`）。运行时启动器将 argv 原样透传给 Agent。

| 字段 | 内容 |
| --- | --- |
| Agent | 已接入的 Agent 标识 |
| 工作区 / 任务 | 工作区授权与任务标识 |
| 开始 | 启动前持久化的开始事件时间戳 |
| 结束 | 终态事件时间戳；pending/unknown 时缺失 |
| 退出 | 退出码或终止信号；pending/unknown 时缺失 |
| 资源用量 | 终态事件上的 rusage：CPU 时间与峰值 RSS |
| 写入范围 | 生效的授权写入目录 |
| argv | 仅参数个数与 SHA-256 摘要，不落参数正文；运行时 argv 仍原样透传 |

不存储也不展示 argv 正文、文件内容、prompt 或命令输出（见[安全边界](../../SECURITY.md)）。记录接入现有哈希链，由 `verify` 校验连续性、顺序与启动回执配对。若启动器或宿主机在持久化终态事件前丢失进程，回执保持 pending/unknown：`verify` 报告为待完成，不伪造成功、不自动重复执行，对账也只能记录未知结果（例如 `acknowledge`）。启用 C 时，代理出口事件（目标域名、放行/拒绝决定与时间）是同一哈希链 journal 中的独立记录；拒绝事件同样是独立记录。它们不是额外运行或终态，绝不关闭启动，`verify` 则连同启动回执校验出口回执。

### `restore`

移除该 Agent 的 shim 与接入记录；共享 `PATH` 受管标记块只在最后一项被还原或 `restore --all` 时移除。仅当以下验证全部通过时才算还原成功：

- 命令解析回到原路径。
- 原可执行文件 SHA-256 仍等于接入时记录的摘要。
- 再次启动产生与接管前一致的进程与环境（仅少了被移除的父进程层；共享标记块的 `PATH` 项在其它 Agent 仍被覆盖时保留，标记块移除后随之消失）。

还原可逆且幂等。

## 形态

已定：薄启动器二进制由独立 workspace 包 `crates/agentos-launcher` 产出，复用 SDK 的策略、profile 生成与 journal 模块，并隔离于运维 CLI 专属依赖。不做完全独立实现。运维子命令与只读控制台留在 `agentos-runtime`；启动器委托给同级运维二进制，缺失时 fail-closed。两个产物从同一 workspace 修订与锁文件一起构建发布，策略与证据保持单一真源。

## 默认策略

`run` 下已接入 Agent 的目标默认值：

| 维度 | 默认 |
| --- | --- |
| 读 | 授权工作区、系统库与运行时 |
| 写 | 仅工作区内的授权子目录 |
| 敏感路径 | 拒绝：`.env`、`.git`、`.ssh`、`.aws`、`.npmrc`、`.agentos` 及 [`executor/macos.rs`](../../crates/agentos-sdk/src/executor/macos.rs) 现行规则匹配的其它名称 |
| 网络 | 默认拒绝（A）；需要联网的任务显式启用壳内 loopback 出口代理（C），按域名放行并记录；不做整开放行（B） |

启用 C 时，代理是每次启动的本地 loopback 子进程（非驻留 daemon），并计入每次启动的开销预算。

### 自更新 CLI

`cover` 记录的是「解析路径 + 接入时哈希」，用于还原校验；`run` 并非每次执行都做 sha256 pin。自更新 CLI 仍可正常工作；若可执行文件发生变化，`restore` 报告摘要不匹配。这与固定工具的 `run` 不同：后者在 `validate` 中因摘要变化返回 `tool_changed`。

## 对 Agent 的可见面

唯一可见变化：

- 父进程链多一层。
- `PATH` 前置一项。
- 越界时收到沙箱拒绝错误。

其它不变。「非侵入」指 Agent 侧零改造、零配置；唯一对用户配置的接触是受管标记块，不是隐形强制。

## 明确不做

| 拒绝的方案 | 理由 |
| --- | --- |
| 整机拦截 | 侵入性强，破坏正常启动预期，难以干净还原。 |
| 守护进程 | 增加内存、生命周期与故障模式；启动覆盖不需要。 |
| 系统扩展 / 内核扩展 | 安装、签名与更新负担重；逐 Agent 覆盖不需要。 |
| `LD_PRELOAD` / `ptrace` 注入 | 脆弱、依赖平台与 Agent，易被检测或绕过。 |
| 改 Agent 配置或提示词 | 违背定位边界；Agent 不应需要知道 AgentOS 存在。 |
| 默认 MCP 代理 | 需要 Agent 配合（L3）且改变其工具面；仅可选、默认不装。 |
| 遥测上传 | 仅本地操作者状态；不外发。 |

## 既有限制

与定位文档一致：

- 绝对路径调用、GUI/IDE 直接拉起、接管前已运行的进程、非 `PATH` 入口绕过 shim。
- 不承诺全量 syscall 审计。
- 拒绝不自动进 journal。macOS 上 `sandbox-exec` 拒绝只进系统统一日志，需按 pid 与 profile 关联；记录拒绝属待建观测项。

## 开销预算

每次启动：仅多一次 `exec`、一次 profile 生成、一份逻辑 journal 回执（启动前一次开始追加，正常结束或信号退出时一次终态追加；中断的启动只保留开始事件并保持 pending/unknown）；启用 C 时另加一个每启动 loopback 代理子进程（非常驻）及其独立出口记录。无常驻内存、CPU 或轮询。控制面按需从同一份状态与 journal 只读渲染，无 daemon。

## 里程碑

| 里程碑 | 范围 | 可观测验收 |
| --- | --- | --- |
| M1 | macOS 最小闭环：`cover` / `run` / `restore`、退出码与信号透传、默认 profile、journal、`verify` | 正常命令解析在壳内启动 Agent；交互式 TTY 与 Ctrl-C 行为同前；退出码与信号保留；授权写入成功，越界与敏感路径写入被沙箱拒绝；后端缺失返回 `backend_unavailable`；每次运行一份逻辑回执（同一 run ID 下先持久化开始事件，再追加一个终态事件；出口与拒绝记录不增加运行或终态）且 `verify` 通过，中断运行保持 pending/unknown，不自动重复执行；`restore` 后解析回原路径且摘要一致；双 Agent 还原：cover A、B 后 restore A，新 shell 中 B 仍命中 shim、A 回到原路径；restore B 后共享标记块移除；壳内嵌套调用只包一层且规则继承；壳外预置同名标记变量或伪造标识时仍被包壳（不能包壳时拒绝启动），绝不脱壳。 |
| M2 | 只读控制面：从同一状态与 journal 渲染资源、已覆盖 Agent、任务与证据 | 按需渲染，无 daemon 或常驻端口；`cover`/`restore` 立即反映；不向状态写入；运行/任务按每个 run 一份逻辑回执展示并如实标出 pending/unknown，出口/拒绝记录不显示为额外运行或终态。 |
| M3 | Linux 后端（Landlock ABI 3+ 与 seccomp）、已定网络姿态（A 默认、C 显式启用代理）、拒绝观测 | Linux 上覆盖与 M1 相同的允许/拒绝用例；后端不可用即 fail-closed；已定网络姿态按规格生效；拒绝在可关联时以来源 `observed` 记录，否则如实报告不可用；出口与拒绝记录接入哈希链但不增加运行或终态，也不关闭待完成启动。 |

## 开放问题

留待本人决定，本设计不拍板。

1. **Orca 预览材料归属：**`docs/orca-preview.md` 及配套是否迁回私有层。启动接管不依赖它们；本轮不删、不改、不重命名。
