# 实施计划

[English](implementation-plan.md) · [产品定位](../positioning.zh-CN.md) · [启动接管](launch-takeover.zh-CN.md) · [Agent 接入](agent-onboarding.zh-CN.md) · [安全边界](../../SECURITY.md)

本文把[产品定位](../positioning.zh-CN.md)、[启动接管](launch-takeover.zh-CN.md)与 [Agent 接入](agent-onboarding.zh-CN.md)中的目标设计拆成 M1–M3 的可执行计划：任务分解、负责人建议、依赖与可观测验收。只定义产品、契约与任务边界，不写实现代码。目标设计与当前代码的差距仍以[现状差距](../positioning.zh-CN.md#现状差距)为准。

## 目标与非目标

目标：从当前 Rust 内核（授权、受控执行、观测、公开契约）推进到「壳 + SDK + CLI + 只读控制面」的 M1–M3 全量交付。非目标与[产品定位](../positioning.zh-CN.md)一致：不派任务、不选模型、不编排多 Agent、不改 Agent 配置或提示词、不替 Agent 决策、不读对话正文或私有会话日志。

沿用定位、启动接管与接入三份契约的已定决策，不在本计划重新讨论：

- 壳内网络默认拒绝（A）；需要联网的任务显式启用壳内 loopback 出口代理（C），按域放行并记录出口；不采用整开放行（B）。
- 启动器为薄启动器二进制，复用 SDK 的策略、profile 生成与 journal 模块。
- 逐 Agent 显式 `cover` 与 `restore`；同时支持按名称绑定与按路径绑定。
- 嵌套防重包 fail-closed：只有能核实确属同一次受管壳启动后代的调用方才复用已生效约束，其余情况一律包壳或拒绝。
- 覆盖分级 L0–L4 不变；完整覆盖只承诺 L4。
- 控制面只读、按需渲染，无常驻 daemon。
- Orca 预览材料归属留待本人决定，不在本计划范围内。

## 目标、现状与差距

基线：`origin/main` 中已合入启动接管与接入设计的提交。除[现状差距](../positioning.zh-CN.md#现状差距)表的五行外，还有以下与实施直接相关的差距：

| 领域 | 目标设计 | 当前状态 | 代码位置 |
| --- | --- | --- | --- |
| 启动接管 | `cover` / `run` / `restore`，`PATH` shim、逐 Agent 接入记录、共享标记块、幂等还原 | 无 shim、接入记录或 shell 标记块；无接管命令 | [main.rs](../../src/main.rs)、[registry.rs](../../crates/agentos-sdk/src/registry.rs) |
| 启动入口 | 工作区授权 profile 施加到整棵交互式进程树；argv0、TTY、信号与退出码透明；每次运行一份逻辑回执（同一 run ID 下先持久化开始事件，正常结束或信号退出追加一个终态事件） | `run` 仅执行固定工具 argv，带超时并捕获截断输出 | [executor/mod.rs](../../crates/agentos-sdk/src/executor/mod.rs) |
| 策略 profile | 按工作区授权为整棵进程树生成，由启动器与固定工具执行器共用 | 仅按工具 spec 生成；缺少整树构造器 | [executor/macos.rs](../../crates/agentos-sdk/src/executor/macos.rs) |
| 网络 | 默认拒绝；显式启用每次启动的 loopback 出口代理，按域放行并把出口事件写入 journal | 网络无条件拒绝；无代理、无开关、无按域规则 | [executor/macos.rs](../../crates/agentos-sdk/src/executor/macos.rs) |
| journal 与 verify | 启动生命周期、出口与拒绝事件并入同一哈希链；每个 run 一份逻辑回执：同一 run ID 下先持久化开始事件，再追加一个终态事件；出口与拒绝记录不算额外运行或终态；`verify` 校验连续性、顺序与启动回执配对；中断保持 pending/unknown | journal 覆盖 broker 动作、Hook、自报与探测；无启动生命周期或出口事件；现有 `verify` 校验哈希链连续性、序列顺序与 `open_runs` 中的 pending，不校验逐 run 的启动回执配对 | [store.rs](../../crates/agentos-sdk/src/store.rs)、[observe.rs](../../crates/agentos-sdk/src/observe.rs) |
| 拒绝观测 | 可按 pid/profile 关联时以来源 `observed` 记录；否则如实报告不可用 | 无拒绝事件 | [executor](../../crates/agentos-sdk/src/executor)、[observation](../../crates/agentos-sdk/src/observe.rs) |
| 控制面 | 单一只读入口页、四个区块、零写入、按需 loopback 或离线导出 | 交互式控制台：八个页面视图（`home`、`files`、`resources`、`tools`、`network`、`agents`、`events`、`projects`）和写入路由（enrollment、rescan、verify）；离线导出复用同一多视图页面 | [console.rs](../../src/console.rs)、[dashboard.rs](../../src/dashboard.rs)、`assets/console.*` |
| Linux 后端 | 与 macOS 相同的整树启动 profile 及允许/拒绝用例 | Landlock ABI 3+ 与 seccomp 仅用于固定工具 | [executor/linux.rs](../../crates/agentos-sdk/src/executor/linux.rs) |

## 三个交付面

三个交付面共用同一真源：策略、profile 生成、接入状态、启动执行与 journal 位于 `crates/agentos-sdk`；CLI 与控制面只做请求翻译与展示，不得重复实现权限检查。

### SDK（Rust）

`crates/agentos-sdk` 是对外可编程入口，也是权限与证据的唯一所有者。现有 `api.rs` 契约（`AgentOs`、`AgentSession`、`Error`/`Result`、`Scope`）保持兼容；新能力扩展 `AgentOs` 与新增 launch 模块，不绑定 CLI。

建议模块划分：

| 模块 | 职责 | 与现有代码的关系 |
| --- | --- | --- |
| `policy/`（新） | 按工作区授权生成覆盖整棵进程树的沙箱 profile：读根、授权写子目录、敏感路径拒绝、网络姿态参数。是授权与启动选项的纯函数。 | 从 [executor/macos.rs](../../crates/agentos-sdk/src/executor/macos.rs) 与 [executor/linux.rs](../../crates/agentos-sdk/src/executor/linux.rs) 提取并泛化 `policy_rules`；固定工具执行器同样使用。 |
| `launch/binding.rs`（新） | 接入模型：按名称绑定与按路径绑定记录；解析原可执行文件时跳过 shim 目录；接入时记录摘要；状态分类（正常、被遮蔽、缺失、路径失配、摘要变化）。 | 复用 [registry.rs](../../crates/agentos-sdk/src/registry.rs) 与 [resources/mod.rs](../../crates/agentos-sdk/src/resources/mod.rs) 的可执行文件解析与安全路径规则。 |
| `launch/shim.rs`（新） | 创建与移除逐 Agent shim；幂等插入、解析与移除 `PATH` 受管标记块；仅在最后一项还原时移除标记块；`cover --check` 报告 PATH 顺序。 | 仅接触用户 shell 启动文件中的受管标记块与 shim 目录。 |
| `launch/run.rs`（新） | 启动器核心：核对绑定、选择包壳或经核实的直通、生成 profile、持久化开始事件、原样透传 argv0 与 argv、直通 I/O 与信号、等待整棵进程树、采集 rusage，并在正常结束或信号退出时于同一 run ID 下追加恰好一个终态事件（`exited` 或 `signaled`）；中断的启动只保留开始事件并保持 pending/unknown。 | 复用 [executor/mod.rs](../../crates/agentos-sdk/src/executor/mod.rs) 的后端 `require_backend` 行为、进程树检查与资源统计。 |
| `launch/nested.rs`（新） | 嵌套防重包 fail-closed：用环境中的本次壳运行标识核对父进程链与活动运行记录；核实为同次后代时才直接 `exec` 原程序；伪造、残留或预置值一律转正常包壳或拒绝。 | 新增。标记只是线索，不是授权。 |
| `launch/restore.rs`（新） | 逐 Agent 与 `--all` 还原及验证：命令解析回到原路径、原可执行文件摘要与接入时一致、再次启动的进程与环境对照；漂移时如实失败。 | 新增。 |
| `launch/scan.rs`（新） | 被动 L0 发现：`PATH` 与标准安装位置、真实可执行路径、小编号注册表中的已知显示名；不是适配器。 | 复用 [registry.rs](../../crates/agentos-sdk/src/registry.rs) 的发现方式。 |
| `launch/journal.rs`（新，薄） | 通过现有 store 哈希链追加启动生命周期、出口与拒绝记录；维护每个 run 一份逻辑回执（一个开始事件、至多一个终态事件，出口与拒绝记录不产生额外终态）；为控制面查询近期启动、pending/unknown 结果与拒绝证据。 | 使用 [store.rs](../../crates/agentos-sdk/src/store.rs) 的 `Store::emit` 与现有 journal 列；扩展 `open_runs` 关闭条件，使出口/拒绝记录不会关闭一次启动。 |
| `egress/`（新，M3） | 每次启动的 loopback 出口代理：域名允许表、默认拒绝、仅绑 loopback、生命周期归属本次启动子进程、出口事件写入 journal。 | 新增；复用后端 profile 拒绝直连网络并只允许 loopback。 |
| `observe/denials.rs`（新，M3） | 可按 pid/profile 关联时将宿主机拒绝记录映射为来源 `observed` 的 journal 事件；否则暴露明确的不可用结果。 | 扩展 [observe.rs](../../crates/agentos-sdk/src/observe.rs)。 |
| `control_plane.rs`（新） | 控制面只读投影：资源概览、已接入 Agent、近期/进行中的壳内启动、证据与拒绝、已知不可得项、采样时间。 | 复用 [overview.rs](../../crates/agentos-sdk/src/overview.rs)、[resources](../../crates/agentos-sdk/src/resources)、[registry.rs](../../crates/agentos-sdk/src/registry.rs) 与 launch 查询。 |

公开 SDK 面（契约名称；M1 期间定稿签名，不破坏既有 `api.rs`）：

| 领域 | `AgentOs`（或 launch 模块）入口 | 契约 |
| --- | --- | --- |
| 发现 | `scan_launch_candidates()` | 返回已安装 Agent CLI 的真实解析路径、已知显示名、shim 是否会被遮蔽。只读，不改接入状态。 |
| 接入 | `cover(target, mode)`，target 为命令名或绝对可执行路径；可选 `cover_all()` 便利方法；`cover_check()` | 写 shim、接入记录与受管标记块；按路径绑定时，若跳过 shim 目录按名称解析结果不等于绑定路径，接入即拒绝。 |
| 运行 | 启动器入口 `launch_run(request)`，含可执行文件/绑定、工作区授权、任务、argv、可选网络模式 | 需要已解析的工作区授权与宿主机后端；运行时将 argv 原样透传给 Agent；在开始事件与一个终态事件后返回退出状态/信号与本次 journal run ID；不存储 argv 正文（journal 仅记录参数个数与 SHA-256），也绝不展示正文。 |
| 还原 | `restore(target)`、`restore_all()` | 可逆、幂等；仅当三项还原校验全部通过才算成功；如实报告摘要或路径失配。 |
| 状态与校验 | `launch_status()`；既有 `verify()` 扩展为同时校验启动、出口与拒绝记录的连续性与配对 | `verify` 校验哈希链、顺序与逐 run 的启动回执配对：恰好一个已持久化开始事件、零或一个终态事件（`exited` 或 `signaled`）、终态只在开始之后；出口与拒绝记录计入链但不计为运行或终态；中断保持 pending/unknown。现有 `verify` 只校验哈希链与序列顺序并报告 `open_runs` 中的 pending。 |
| 控制面 | `control_plane_snapshot(limit)` | 从同一状态与 journal 读取的只读投影；只读打开状态库，不写入。 |
| 拒绝（M3） | `denial_observation_capability()`；拒绝查询并入 status/snapshot | 能力对象明确可用或不可用及原因；绝不伪造拒绝事件。 |

兼容与边界规则：

- 现有 `AgentOs`/`AgentSession` 方法与错误码行为不变；为启动场景新增错误码（如缺少绑定、路径失配、嵌套核实失败、后端不可用、还原校验失败）。
- SDK 不依赖 CLI。薄启动器是 `launch` 模块的消费者，而非反向依赖；宿主机可不安装 CLI 直接调用同一 API。
- journal 保持只追加与既有哈希链；仍不记录或展示 prompt、文件正文、命令输出或 argv 正文；运行时 argv 原样透传给 Agent。启动回执字段按[启动接管](launch-takeover.zh-CN.md#run)约定，另加代理出口（目标域名、放行/拒绝、时间）与拒绝来源。
- 新增持久状态（接入记录、无法完全由现有 journal 列承载的启动/出口记录）经带版本号的 schema 迁移落地，支持失败回滚且保留旧事件。
- 现有列映射约定：启动在启动 Agent 前以状态 `started` 在本次 run ID 下持久化一个开始事件，正常结束或信号退出时在同一 run ID 下追加一个状态为 `exited` 或 `signaled` 的终态事件；出口事件用 kind `observed`、op `egress`、状态 `ok` 或 `denied`；拒绝事件用 kind `observed`、op `denial`，仅可关联时来源为 `observed`。出口与拒绝记录是同一哈希链中的独立记录，不是额外运行或终态。现有 `open_runs` 触发器在 `started` 时打开、在任意非 `started` 状态时关闭，现有 `verify` 只校验链连续性与顺序；拟议迁移把关闭条件收窄到启动终态，并扩展 `verify` 校验启动回执配对。中断的运行保留开始事件并保持 pending/unknown，不伪造终态、不自动重复执行。`space` 为工作区授权标识，`agent` 为已接入 Agent 标识，`task` 为任务标识。

### CLI

决策：把薄启动器作为独立 workspace 包 `crates/agentos-launcher` 构建，产出 `agentos` 二进制。启动器只依赖 `agentos-sdk`（以及它直接需要的最少 crate），不依赖根包 `agentos-runtime` 或运维 CLI 专属依赖（例如 clap、控制台传输或页面资产）。在根包内增加第二个二进制不能隔离依赖图，也不保证启动更快，因为两个产物共享同一个包依赖闭包。保留 `agentos-runtime` 及其既有命令兼容；根包共享库模块承载运维接管命令与只读页面，shim 热路径与 `run` 位于启动器包并直接调用 SDK 的 launch 模块。

| 选项 | 后果 | 结论 |
| --- | --- | --- |
| 只扩展 `agentos-runtime` | 单一产物；但每次 Agent 启动都带入完整运维 CLI 依赖（含 clap），启动器生命周期与运维 CLI 发布耦合。 | 不作为启动器入口。 |
| 根包新增 `agentos` 二进制 | 共享同一个包依赖闭包；启动器产物仍带入运维 CLI 依赖，不能保证启动改善；启动器与运维 CLI 无法独立构建或发布。 | 不采用。 |
| 独立 workspace 包 `crates/agentos-launcher` 产出 `agentos`，复用 SDK | 启动器依赖图不含根包与运维专属依赖；shim 与 `run` 只链接 SDK；运维子命令与只读控制台留在 `agentos-runtime`；两个产物从同一 workspace 修订、锁文件与兼容版本一起发布。 | 推荐。 |

`agentos` 在 `run` 路径保持极简参数处理：shim 以内部 shim 选择参数调用启动器，其余参数不被启动器解释，原样透传给 Agent，绝不吞掉 Agent 自身 flag。启动器直接处理内部 shim 选择参数与 `run`（显式或来自 shim），并把运维子命令（`scan`、`cover`、`restore`、`status`、`verify`、`console`）委托给安装布局中同级的 `agentos-runtime` 二进制，参数原样透传；该二进制缺失或不可执行时 fail-closed 给出可操作错误。`agentos-runtime` 既有命令不变，并通过根包共享模块提供同样的接管命令（`scan`、`cover`、`restore`、`run`、`status`、`verify`、`console`）；其 `run` 调用同一个 SDK 启动入口。shim 绝不把 `run` 热路径路由到 `agentos-runtime`。发布时两个二进制从同一 workspace 修订、锁文件与兼容版本一起构建并交付。

命令面：

| 命令 | 形式 | 行为 |
| --- | --- | --- |
| `scan` | `agentos scan` | L0 被动发现已安装 Agent CLI 及解析路径；不做任何修改。 |
| `cover` | `agentos cover <name>`、`agentos cover /abs/path/foo`、`agentos cover --all`、`agentos cover --check` | 写 shim、接入记录与受管标记块；按路径绑定校验；`--check` 报告 PATH 解析结果与遮蔽目录。 |
| `restore` | `agentos restore <name>`、`agentos restore --all` | 逐 Agent 或全量还原并验证；幂等。 |
| `run` | `agentos run <cmd...>` | 显式一次性壳内启动，复用同一 profile 与 journal 路径；按路径绑定失配时亦可 `agentos run /abs/path/foo ...`。 |
| `status` | `agentos status` | 与控制面同源的只读摘要（机读）。 |
| `verify` | `agentos verify` | 校验 journal 连续性、顺序、一始一终的启动回执配对及独立出口/拒绝记录；完成的启动恰有一个终态，中断保持 pending/unknown。 |
| `console` | `agentos console`（按需 loopback）、`agentos console --export`（离线静态导出） | 启动重设计后的只读控制面；无常驻 daemon，空闲或 Ctrl+C 退出。 |

shim 通过解析到的启动器路径委托；启动器缺失或不可执行时 fail-closed 给出可操作错误，绝不绕过壳。面向用户的错误统一为稳定错误码加简明说明。

### 只读控制面（重新设计）

一句话：只读、按需启动的单一入口页——仅在操作者请求时启动临时的 loopback 服务（私有一次性链接）或离线静态导出——展示壳做了什么、有哪些证据，没有写入路径。

产品信息架构——单页四区块：

1. **概览。** 本机可供工作区使用的资源：CPU 数与负载、内存总量与可用量、相关卷的磁盘总量与可用量，以及已登记工作区的安全显示路径、启用状态与读/写授权。每项采样带采样时间；不可用或不可测的值如实说明。
2. **已接入 Agent。** 每项接入一行：Agent 名称、绑定方式（按名称或按路径）、解析到的可执行文件显示路径、覆盖状态（已覆盖、被遮蔽、路径缺失、路径失配、摘要变化）、当前是否覆盖、启动器是否就绪。明确区分「已安装」「已接入」「正在覆盖」。
3. **运行 / 任务。** 本次与近期壳内启动：Agent、工作区、任务标识、开始与结束时间、退出码或终止信号、CPU 时间、峰值 RSS、生效写入范围、journal run ID。每个 run 一份逻辑回执（同一 run ID 下的开始与终态）；出口与拒绝记录不显示为额外运行或终态。进行中的启动标为待完成；未知结果标为未知，不标成功。
4. **证据与拒绝。** journal 摘要（条目数、head、`verify` 状态、无终态事件的 pending/unknown 运行）、近期拒绝及来源（`observed` 或自报）、启用 C 时的出口回执（域名、放行/拒绝、时间），以及「已知不可得项」清单，例如尚未关联的拒绝日志或尚未验证的平台后端。

交互约束：

- 页面零写入：没有接入开关、没有重新扫描触发、没有配置编辑、没有任务派发、没有模型选择、没有「运行」或「重试」动作、没有会改状态的 verify 触发。
- 拒绝操作路径只有查看：拒绝行可展开查看已记录字段与来源，仅此而已。
- 只读传输：在线模式仅在私有一次性会话凭据与同源校验下提供读取端点，只绑 loopback，空闲退出；状态库以只读方式打开。离线模式内嵌快照并禁止网络连接。
- 空态、未知与未测如实显示：「暂无已接入 Agent」「暂无启动记录」「采样不可用」「此宿主机拒绝观测不可用」「此平台尚未验证」按原样展示，绝不渲染成 0、绿色或成功。
- 不展示 argv 正文、prompt、文件内容、命令输出、会话链接或凭据；只展示[安全边界](../../SECURITY.md)允许的 journal 字段。

视觉与实现建议：

- 清爽简单：单一入口页、四个纵向区块、少块面，不保留多标签页选择器。旧八个页面视图（`home`、`files`、`resources`、`tools`、`network`、`agents`、`events`、`projects`）与旧交互式控制台行为被替换，不并行保留。
- 本计划只定结构与信息架构。视觉规范（token、组件、字体、色彩、间距）在开发时按项目前端规则并读取其锁定版本选型；不在本仓库复制或分叉该标准。
- 实现复用 [console.rs](../../src/console.rs) 的传输加固（仅 IPv4 loopback、私有 token、同源与请求头检查、空闲超时）与 [dashboard.rs](../../src/dashboard.rs) 的快照内嵌方式，但采用新的页面资产与新的只读快照投影；旧资产直接替换，不在此上叠加另一个视图。

## 里程碑与任务分解

负责人建议是角色而非具体人员：SDK（核心策略/journal/执行）、Platform（macOS/Linux 后端）、CLI、Control plane（页面/传输）、QA（测试/验收）。每个任务只在其聚焦测试与仓库门禁通过后合入。

### M1 — macOS 最小闭环

目标：macOS 上完成 `cover` / `run` / `restore`，支持按名称与按路径绑定、覆盖整棵进程树的授权 profile、透明启动器行为、嵌套 fail-closed、每次运行一份逻辑回执与 `verify`。

| 任务 | 负责人建议 | 依赖 | 涉及文件/模块 | 交付与可观测验收 |
| --- | --- | --- | --- | --- |
| M1-1 启动状态与 journal 契约 | SDK | — | `crates/agentos-sdk/src/store.rs`、新迁移、`launch/journal.rs`、`api.rs` | 接入记录与启动/出口/拒绝事件的 schema 迁移，含回滚测试；迁移把运行关闭条件收窄为仅启动终态关闭 `open_runs`；一次启动在启动前持久化一个开始事件，并在同一 run ID 下追加一个终态事件（`exited`/`signaled`）；独立出口/拒绝记录绝不打开或关闭运行；`verify` 覆盖链连续性、顺序与启动回执配对；中断运行保持 pending/unknown；旧事件保持不变；运行时 argv 原样透传，但仅存参数个数与 SHA-256，且不展示正文。 |
| M1-2 工作区授权 profile 构造器 | Platform + SDK | M1-1（仅接口） | 新 `policy/`、`executor/macos.rs`、`executor/mod.rs` | 按工作区授权为整棵进程树生成纯 profile：读根、仅授权写子目录、敏感名称拒绝、默认网络拒绝；原始路径只经沙箱参数传入；固定工具执行器复用且行为不变；覆盖允许/拒绝写、敏感路径、后端缺失的单测。 |
| M1-3 发现、命名与绑定 | SDK | M1-1 | 新 `launch/scan.rs`、`launch/binding.rs`，复用 `registry.rs` | `scan` 被动列出已安装 CLI 与真实路径；按名称与按路径记录；按路径接入时若跳过 shim 目录的解析结果不等于绑定路径则拒绝；遮蔽/缺失/失配状态分类有测试。 |
| M1-4 shim、标记块与 PATH 核对 | SDK + CLI | M1-3 | 新 `launch/shim.rs`；最小 `crates/agentos-launcher/src/main.rs` | 逐 Agent 写 shim；受管标记块幂等插入 `PATH` 前；`cover --check` 报告遮蔽目录；逐 Agent 还原在还有其它接入时保留标记块，最后一项或 `--all` 时移除；shim 解析启动器路径并以内部 shim 选择参数调用，不经过 `agentos-runtime`。 |
| M1-5 启动器运行路径 | SDK + Platform | M1-1、M1-2、M1-3 | 新 `launch/run.rs`、`launch/nested.rs`；`executor/macos.rs` | 正常命令解析在壳内启动；原样透传原 argv0、真实路径与 argv；stdin/stdout/stderr 与 TTY 直通不缓冲；保留信号与进程组，Ctrl-C 行为同前；退出码与信号终止透传；启动前持久化开始事件，正常结束或信号退出时在同一 run ID 下追加一个终态事件（每次运行一份逻辑回执）；中断的启动保持 pending/unknown，不自动重复执行；采集 rusage；检查与后端可用性在运行开始前完成，后端缺失返回 `backend_unavailable`；壳内嵌套只包一层并继承外层规则；壳外预置同名标记或伪造标识时仍包壳或拒绝，绝不脱壳。 |
| M1-6 还原与验证 | SDK + CLI | M1-4、M1-5 | 新 `launch/restore.rs`、`api.rs` | `restore <name>` 与 `restore --all` 可逆且幂等；校验命令解析回原路径、摘要等于接入时摘要、再次启动的进程/环境对照；摘要或路径漂移时如实失败。 |
| M1-7 薄启动器包与运维命令模块 | CLI | M1-3、M1-4、M1-5、M1-6 | 新 `crates/agentos-launcher/Cargo.toml` 与 `src/main.rs`；根包共享库模块；`src/main.rs` | `agentos scan/cover/restore/run/status/verify/console` 可用；`agentos` 只链接 `agentos-sdk` 与自身最少 crate，绝不链接根包或运维专属依赖，并把运维子命令委托给同级 `agentos-runtime`，参数透传且缺失时 fail-closed；`run` 路径原样透传 Agent 参数且不启动 `agentos-runtime`；`agentos-runtime` 既有命令不变并通过共享模块提供同样接管命令；无重复实现。安装/升级/回滚检测到已有同名 `agentos` 时 fail-closed，不替换它也不把 `PATH` 前置；验证只用隔离 HOME、临时 shell 启动文件、独立 Cargo target 目录与临时 PATH/绝对路径，保持已有同名 CLI 的解析与功能不变；不实际安装、不改变真实 PATH/shell 配置、不覆盖本机运维 CLI。 |
| M1-8 M1 契约与验收测试 | QA | M1-5、M1-6（与 M1-7 并行） | `crates/agentos-sdk/tests/`、`tests/cli.rs`、`tests/contracts/` | 自动化覆盖接入验收节与 M1 行：双 Agent 还原、壳内嵌套只包一层、伪造/预置标记、按路径失配拒绝且不执行同名 B、TTY/信号/退出码透传、后端不可用、每次运行一份逻辑回执（启动前持久化开始事件、退出或信号退出恰有一个终态、拒绝重复或乱序事件、出口/拒绝不算额外终态）、中断保持 pending/unknown 且 `acknowledge` 记 unknown 不重复执行、argv 运行时透传但不存储/展示、启动回执 `verify`、允许/越界/敏感路径写入，以及安装冲突回滚：在隔离 HOME、临时 shell 配置、独立 Cargo target 与临时 PATH/绝对路径中，已有同名 `agentos` CLI 的解析与功能不变。仅用合成工作区与临时状态。 |

并行波次：第一波 = M1-1、M1-3（在状态契约之后）、M1-2；第二波 = M1-4、M1-5；第三波 = M1-6、M1-7；M1-8 随第二波用夹具起步，在 M1-7 后收尾。

风险与回滚：

- macOS `sandbox-exec` 已弃用；把 profile 生成保持在独立、纯函数的 `policy/` 中，后端隔离，替换后端时不改 launch/journal 契约。若某宿主无法表达整树规则，以 `backend_unavailable` 拒绝并只回滚该任务，绝不为无约束启动兜底。
- shell 启动文件改动是唯一用户配置接触点；标记块解析保持严格，`restore --all` 能独立移除标记块；测试要求原文件逐字节还原。
- 启动器安装与升级绝不静默替换已有同名 `agentos` 命令、前置或改写 `PATH` 遮蔽它，也不修改其文件或 shell 配置。发生冲突时在任何改动前 fail-closed 并给出可操作冲突错误；只有 AgentOS 之前在该精确路径安装并记录过的启动器才可替换。回滚只移除 AgentOS 自有产物，保持既有命令不变。所有验证只用隔离 HOME、临时 shell 启动文件、独立 Cargo target 目录与临时 PATH/绝对路径；绝不实际安装、改变真实 PATH 或 shell 配置、覆盖本机运维 CLI。
- 信号/TTY 回归影响面最大；回滚为撤回启动器任务并暂停 `cover`/`run` 验收，已写入状态仍可由 `status`/`verify` 读取。

M1 退出标准：

- [接入验收](agent-onboarding.zh-CN.md#验收)全部场景通过：双 Agent 还原在新 shell 中生效；壳内嵌套只包一层；壳外预置或伪造标记绝不脱壳；按路径失配拒绝启动且不执行错误二进制，显式 `run /abs/path/foo` 仍可用。
- [启动接管里程碑](launch-takeover.zh-CN.md#里程碑)的 M1 行全部满足：正常解析在壳内运行；交互 TTY 与 Ctrl-C 同前；退出码与信号保留；授权写入成功、越界与敏感路径写入被沙箱拒绝；后端缺失返回 `backend_unavailable`；每次运行一份逻辑回执（同一 run ID 下先持久化开始事件，再追加一个终态事件；中断保持 pending/unknown，不自动重复执行；出口/拒绝不算额外运行或终态）且 `verify` 通过；还原后解析回原路径且摘要一致；共享标记块移除规则成立。
- 启动器打包验收：`agentos-launcher` 依赖图不含根包与运维专属依赖；两个二进制从同一 workspace 修订与锁文件构建；shim 与 `run` 路径直接启动 `agentos`，不启动 `agentos-runtime`；启动路径与启动开销经测量记录，不作为既成结论。
- 安装冲突验收：在隔离测试环境中已有同名 `agentos` CLI 时，安装/cover/restore/回滚尝试 fail-closed 或仅限 AgentOS 自有文件，绝不静默替换、抢 PATH 或改变既有命令的解析与功能；全部检查只用隔离 HOME、临时 shell 配置、独立 Cargo target 与临时 PATH/绝对路径。
- 在 macOS 上用合成工作区与独立临时状态目录验证；`cargo fmt --all --check`、`cargo clippy --workspace --locked --all-targets -- -D warnings`、`cargo test --workspace --locked`、embedded 示例与 Python 契约测试全绿。

### M2 — 只读控制面重设计实现

目标：用上文定义的单一入口只读页替换交互式多视图控制台，从同一状态与 journal 按需渲染，不写任何状态。

| 任务 | 负责人建议 | 依赖 | 涉及文件/模块 | 交付与可观测验收 |
| --- | --- | --- | --- | --- |
| M2-1 只读投影 | SDK | M1-1（启动查询；可在 M1-1 后启动） | 新 `control_plane.rs`、`api.rs`、`overview.rs` | 一个快照对象包含四区块：资源/工作区概览、已接入 Agent 与覆盖状态、运行/任务及用量与逻辑回执（含 pending/unknown；出口/拒绝不计为运行或终态）、证据/拒绝/已知不可得项；只读打开状态库；带采样时间与不可用标记。 |
| M2-2 新单页资产 | Control plane | M2-1 | 替换 `assets/console.html`、`assets/console.css`、`assets/console.js` | 单一入口页四区块，无页面选择器；空态/未知/未测如实显示；无写入控件；长路径与小窗口可用；不残留旧八个视图（`home`、`files`、`resources`、`tools`、`network`、`agents`、`events`、`projects`）。 |
| M2-3 只读传输与离线导出 | Control plane + CLI | M2-1、M2-2 | `src/console.rs`、`src/dashboard.rs`、根包共享模块 | 在线：仅 loopback、私有一次性链接、只读路由、同源检查、空闲退出；离线：静态快照、无网络；两者展示同一投影；状态库只读打开。 |
| M2-4 控制面命令 | CLI | M2-3 | `src/main.rs` 中的共享根包模块；`crates/agentos-launcher/src/main.rs` 中的委托入口 | `agentos console` 与 `agentos console --export`（启动器委托给同级 `agentos-runtime`）以及 `agentos-runtime console` 按需启动，无 daemon、无固定监听端口；打印私有链接或打开浏览器；控制台不链接进薄启动器包。 |
| M2-5 控制面测试 | QA | M2-2、M2-3、M2-4 | UI/传输测试、契约测试 | 按需启动无常驻进程；`cover`/`restore` 再次加载立即反映；浏览与导出前后状态库与 shim 文件零变化；空态、未知采样、verify 失败、pending/unknown 运行与拒绝观测不可用如实展示；出口/拒绝记录不显示为额外运行或终态；离线导出不访问服务器。 |
| M2-6 旧页面移除 | Control plane | M2-2、M2-4 | 删除 `src/console.rs`、`src/main.rs`、资产中的旧多视图页面参数与旧八视图区块 | 不再存在旧页面选择器、旧八视图区块与写入路由；无死资产或兼容别名。 |

风险与回滚：

- 移除写入路由会改变曾用控制台做接入/重扫/校验的操作流程；这些动作保留在 CLI（`agents register/unregister`、`projects --refresh`、`verify`），本计划不把它们重新放回页面。回滚是恢复上一版控制台提交，而不是给新页面加写入路径。
- 项目索引较大时的快照体积：复用 `overview.rs` 的有界上限与分页；页面须如实标注截断。

M2 退出标准：

- [启动接管里程碑](launch-takeover.zh-CN.md#里程碑)的 M2 行：按需渲染，无 daemon 或常驻端口；`cover`/`restore` 立即反映；不写状态。
- 四区块与[只读控制面](#只读控制面重新设计)约束全部到位；运行/任务按每个 run 一份逻辑回执展示并如实标出 pending/unknown；出口/拒绝记录不显示为额外运行或终态；离线导出无需服务器；仓库门禁全绿。

### M3 — Linux 后端、网络姿态 C、拒绝观测

目标：Linux 启动壳对齐、已定网络姿态（A 默认、C 显式启用代理）、拒绝观测及如实报告不可用，全部接入同一 journal 与控制面。

| 任务 | 负责人建议 | 依赖 | 涉及文件/模块 | 交付与可观测验收 |
| --- | --- | --- | --- | --- |
| M3-1 Linux 整树后端 | Platform | M1-2、M1-5 | 新 `policy/` Linux 分支、`executor/linux.rs` | Landlock ABI 3+ 与 seccomp 对启动器施加整树读/写范围、敏感路径与默认网络拒绝；Linux 上通过 M1 相同的允许/拒绝用例；ABI 低于 3 或过滤器设置失败 fail-closed `backend_unavailable`；不遗留子进程。 |
| M3-2 网络姿态 C：出口代理 | SDK + Platform | M1-5、M3-1 | 新 `egress/`、`policy/` 网络开关、`launch/journal.rs`、`store.rs` verify | 仅任务显式启用 C 时启动每次启动的 loopback 代理子进程；仅绑 loopback；壳内直连网络仍被拒绝；按域允许表、默认拒绝；放行/拒绝出口事件（域名、决定、时间）追加到同一哈希链，作为不打开也不关闭启动 run、不是额外终态的独立记录；`verify` 连同启动回执校验出口回执，但不把它们计为运行或终态；代理随启动退出；无常驻 daemon；拒绝任意转发与非 loopback 监听。 |
| M3-3 拒绝观测 | SDK + Platform | M1-5、M3-1 | 新 `observe/denials.rs`、`executor/` 钩子、`control_plane.rs` | macOS 上在有界时间窗内按 pid 与 profile 关联系统统一日志拒绝；Linux 记录后端确实能暴露的内容；无法关联时能力报告不可用且不伪造拒绝事件；已记录拒绝来源为 `observed`，作为不产生运行或终态的独立记录接入哈希链，绝不关闭待完成启动；控制面展示已知不可得项。 |
| M3-4 M3 契约测试 | QA | M3-1、M3-2、M3-3 | Rust 测试、Python 契约测试 | Linux 与 M1 允许/拒绝用例对齐；后端不可用 fail-closed；网络 A 默认拒绝出口、C 仅放行列出域名并拒绝其它域名、出口回执可 verify 且不成为额外运行或终态；代理生命周期不留监听；拒绝可关联时记为 `observed` 且与启动关闭独立，否则不可用；中断运行保持 pending/unknown。 |
| M3-5 控制面 M3 集成 | Control plane | M2-1、M3-2、M3-3 | `control_plane.rs`、页面资产 | 证据区把出口回执与拒绝观测可用性同启动运行/终态分开展示；概览/证据区显示 Linux 后端状态；pending/unknown 运行如实展示；无写入。 |

风险与回滚：

- 代理增加每次启动的进程启动开销；测量启动开销并保持 C 仅显式启用。回滚可对壳禁用 C 而保留 A 默认；已记录的出口回执仍可校验。
- macOS 统一日志关联有延迟与访问成本；按有界尽力而为处理。若无法可靠关联，报告不可用而不是输出猜测的拒绝；这是可接受的 M3 状态。
- 内核 Landlock/seccomp 能力差异：先探测能力并 fail-closed；绝不退化到无约束启动。

M3 退出标准：

- [启动接管里程碑](launch-takeover.zh-CN.md#里程碑)的 M3 行：Linux 覆盖与 M1 相同用例；后端不可用 fail-closed；A 默认与 C 代理按规格生效且出口可校验；拒绝可关联时记为 `observed`，否则如实报告不可用。
- 含出口与拒绝事件的 journal 连续性与校验通过；出口与拒绝记录绝不成为额外运行或终态，也不关闭待完成启动；中断运行保持 pending/unknown；控制面只读反映 M3 数据；两个受支持平台仓库门禁全绿。

## 风险与依赖

| 风险 | 影响 | 缓解 / 后备 | 负责方 |
| --- | --- | --- | --- |
| `sandbox-exec` 已弃用 | 未来 macOS 版本可能移除后端 | profile 生成在 `policy/` 中与后端无关；后端选择隔离；缺失后端一律 fail-closed `backend_unavailable`；评估替代后端时不改 launch/journal 契约。 | Platform |
| macOS 拒绝只在统一日志 | 拒绝事件需按 pid/profile 关联，时效与可用性不定 | 有界关联窗口；仅匹配时写入 `observed`；暴露不可用能力；绝不猜测或伪造事件。 | SDK + Platform |
| 自更新 CLI 路径漂移（Homebrew/cask、版本化安装） | shim 指向旧路径或还原摘要不一致 | 按名称绑定每次启动跳过 shim 目录重新解析；接入时摘要仅用于显示与还原校验；还原如实报告漂移；按路径绑定失配即拒绝。 | SDK |
| PATH 顺序被 IDE/编排器遮蔽 | 覆盖静默失效 | `cover --check` 报告排在 shim 目录之前的遮蔽目录；契约仍为「解析必须命中 shim」；控制面把覆盖状态显示为被遮蔽。 | SDK + CLI |
| TTY 与信号透传回归 | 交互式 Agent 异常或留下孙进程 | 专用进程组处理、启动器不捕获 I/O、Ctrl-C 与信号退出测试、等待整棵进程树、不遗留子进程。 | Platform + QA |
| C 代理每次启动开销 | 联网任务启动变慢 | 仅启用 C 时启动每启动子进程；测基线并记录开销；不轮询、非常驻。 | SDK |
| 代理安全 | 任意转发、非 loopback 监听、凭据泄漏 | 仅绑 loopback；按域允许表；默认拒绝；不记录请求正文；journal 仅记目标域名、决定与时间；显式测试非 loopback 拒绝与未列域名拒绝。 | SDK + Platform |
| 启动器打包与升级 | 启动器或运维二进制缺失、版本不匹配或依赖泄漏 | 专用 `agentos-launcher` 包只链接 SDK；两个二进制从同一 workspace 修订与锁文件一起构建发布；shim 解析启动器，缺失即 fail-closed；启动器委托运维子命令，`agentos-runtime` 缺失即 fail-closed；`cover --check` 报告启动器就绪状态。 | CLI |
| 已有同名 `agentos` CLI | 安装/升级可能覆盖或遮蔽另一个工具 | 任何改动前先检测已有命令或安装目标；只替换 AgentOS 之前在该路径安装并记录过的启动器，否则 fail-closed 给出可操作冲突，保持既有命令、PATH 与 shell 配置不变；测试只用隔离 HOME、临时 shell 启动文件、独立 Cargo target 与临时 PATH/绝对路径。 | CLI + QA |
| 既有契约测试与门禁 | broker、journal、控制台回归 | 增量迁移、保持旧事件列语义、为变更的控制台面更新/新增测试、合入前跑全部门禁。 | QA |

依赖说明：

- M1 仅依赖现有内核模块；M2-1 可在 M1-1 journal 契约落地后开始，并在 M1 状态可用时复用。
- M3 依赖 M1 的 policy/profile 拆分与启动器核心；M3 不阻塞 M1 或 M2。
- 控制面依赖 SDK 投影，不直接依赖 SQLite schema。

## 测试集成与合入门禁

- 既有 `tests/` Python 契约测试与 Rust 集成测试都保留在合入门禁中；新增的启动/控制面契约测试与之并列，仅使用合成工作区、独立临时状态目录与通用占位名称。
- 启动器检查验证 `agentos-launcher` 依赖图不含根包与运维专属依赖、两个二进制从锁定 workspace 构建、shim/`run` 路径直接启动启动器而不启动 `agentos-runtime`，并测量记录启动路径开销与基线，不作为既成结论。
- 每次合入 `main` 必须通过：`cargo fmt --all --check`、`cargo clippy --workspace --locked --all-targets -- -D warnings`、`cargo test --workspace --locked`、embedded 示例，以及仓库定义的 Python 契约测试集。
- 平台用例：M1 测试在 macOS 运行；M3 增加 Linux 运行同一允许/拒绝矩阵。需要后端但平台不支持的测试在验收证据中如实报告不可用，不静默跳过。
- 控制面改动另需验证导航、长路径、小视口、键盘访问、在线与离线视图及零写入；截图与夹具只用合成数据。

## 开放问题

- Orca 预览材料归属（`docs/orca-preview.md` 及配套文件）：留待本人决定；本计划不拍板、不触碰。
- 控制面视觉规范：开发时按项目前端规则读取其锁定版本选型，本计划不固定。
- 本计划不拍板其他事项。

## 明确不在本计划内

- 实现代码、测试代码、示例或资产改动；本文档与定位文档中的链接行除外。
- 修改 `orca-preview` 材料或[接入指南](../clients.md)中的 Orca 预览引用。
- 任何新权限、写入路径、任务派发、模型选择、编排或 Agent 配置编辑。
