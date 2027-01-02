# 产品定位

[English](positioning.md) · [分层设计](architecture.md) · [接入指南](clients.md) · [安全边界](../SECURITY.md)

AgentOS 把本机 Agent 装进壳里跑——壳决定它能用哪些资源（文件范围、网络、算力/磁盘）并留下它做了什么；控制面只读展示资源、已装 Agent、任务、拒绝与证据。

本文描述目标设计；当前实现差距见[现状差距](#现状差距)。

## 范围

| 部分 | 职责 |
| --- | --- |
| 内核 | 现有五层：Resources、Authorization、Execution、Observation、Host adapters（见[分层设计](architecture.md)）。 |
| 壳 | 由宿主机沙箱约束的 Agent 进程树，按工作区授权、网络姿态、算力与磁盘限制资源，并记录其行为。 |
| 控制面 | 只读。展示资源、已装 Agent、进行中的任务、拒绝与证据。 |

明确不做：派任务、选模型、编排多 Agent、改 Agent 配置/提示词、替 Agent 决策、读对话正文或私有会话日志。

主推姿态为**壳内启动**（managed launch）：只有由 AgentOS 启动（壳内）的 Agent 承诺完整覆盖（L4）；壳外 Agent 只到 L0 被动发现与 L1 自报元数据（cwd/项目/任务标识，绝不读会话/日志正文）。

## 覆盖分级

| 级别 | 名称 | 机制 | 是否需要 Agent 配合 |
| --- | --- | --- | --- |
| L0 | 被动发现 | 进程、文件与项目索引 | 否 |
| L1 | 自报元数据 | Agent 提交工作目录、项目与任务标识 | Agent 自报 |
| L2 | 原生钩子 | 客户端 Hook 回调 | 客户端需支持钩子 |
| L3 | 代理 | MCP 服务或 `AgentSession` 调用 | 动作须经 AgentOS |
| L4 | 壳内受约束进程树 | 由 AgentOS 启动的受约束进程树 | 无需 Agent 配合 |

完整覆盖只承诺 L4。L0 与 L1 不读取会话或日志正文。

## 证据承诺

承诺：

1. 越界强制被拦。
2. 主动作有据：进程树、退出、资源用量、写入落点。
3. 经代理的动作有回执，可用 `verify` 核对。

不承诺：

- 全量 syscall 审计。
- 拒绝事件的自动回执。macOS 上 `sandbox-exec` 拒绝只进系统统一日志，需按 pid 与 profile 关联，属待建观测项。

## 接入 = 覆写启动 + 可还原

接入某 Agent 即接管它的启动：经正常命令解析调用该 Agent CLI 的每次启动都被壳包住；不修改、不替换原可执行文件与其配置。

接管可设置还原：撤掉接管即恢复原启动，必须可逆、幂等。还原后的可验证判据：

- 命令解析回到原路径。
- 原可执行文件哈希（SHA-256）未变。
- 再次启动产生与接管前一致的进程与环境。

已知绕过：

- 绝对路径调用。
- GUI/IDE 直接拉起。
- 已在运行的进程。
- 非 `PATH` 入口。

本节只定契约与语义，不涉及实现。

设计文档：[启动接管](design/launch-takeover.zh-CN.md) · [Agent 接入](design/agent-onboarding.zh-CN.md) · [实施计划](design/implementation-plan.zh-CN.md)。

## 现状差距

| 差距 | 当前行为 | 代码位置 |
| --- | --- | --- |
| 只能跑固定短命令 | `run` 仅执行固定 argv 且以 SHA-256 固定的工具，超时 1–600 秒，每流输出上限 64 KiB，无法承载交互式 Agent 会话。 | [executor](../crates/agentos-sdk/src/executor/mod.rs) |
| sha256 pin 挡自更新 CLI | 可执行文件摘要变化即校验失败，返回 `tool_changed`。 | `validate`，[executor](../crates/agentos-sdk/src/executor/mod.rs) |
| 策略按工具而非工作区授权 | 沙箱配置按工具 spec 生成而非按工作区授权；缺少把工作区授权施加到整棵进程树的构造器。 | `policy_rules`，[macos.rs](../crates/agentos-sdk/src/executor/macos.rs) |
| 网络被无条件拒绝 | 网络被无条件拒绝（始终写入 `(deny network*)`），无放行开关也无按域名规则。 | `policy_rules`，[macos.rs](../crates/agentos-sdk/src/executor/macos.rs) |
| 拒绝不回流 journal | 沙箱拒绝未记为事件。 | [executor](../crates/agentos-sdk/src/executor/mod.rs)、[observation](../crates/agentos-sdk/src/observe.rs) |

## 已定

- **壳内网络姿态：**目标姿态：壳默认拒绝网络（A）。需要联网的任务显式启用壳内 loopback 出口代理（C），由代理按域名放行并记录；不采用壳内整开放行（B）。

## 开放问题

留待本人决定：

- **Orca 预览材料归属：**`docs/orca-preview.md` 及配套（`docs/orca-preview*.json`、`examples/orca_preview.py`、`tests/test_orca_preview.py`、`tests/check_orca_schema.py` 及 `docs/clients.md` 中的引用）是否迁回私有层。这些材料是协调层集成示例、非内核范围；本轮不删、不改、不重命名。
