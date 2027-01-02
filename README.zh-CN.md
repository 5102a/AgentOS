# AgentOS

[English](README.md) · [产品定位](docs/positioning.zh-CN.md) · [分层设计](docs/architecture.md) · [接入指南](docs/clients.md) · [安全边界](SECURITY.md)

AgentOS 把本机 Agent 装进壳里跑——壳决定它能用哪些资源（文件范围、网络、算力/磁盘）并留下它做了什么；控制面只读展示系统有哪些资源、装了哪些 Agent、它们正在做什么、被拒了什么。由 AgentOS 启动（壳内）的 Agent 承诺完整覆盖，壳外 Agent 只到被动发现与自报元数据。范围、分级与证据承诺见[产品定位](docs/positioning.zh-CN.md)。

核心由 **Rust SDK** 实现。第一层适配器是 `agentos-runtime` 命令行，提供 MCP 标准输入输出服务、原生 Hook 模板和本机可视化控制台。当前版本面向 macOS 和 Linux。

## 从空环境试用

需要 Rust 1.92 或更新版本、Cargo 和可编译 SQLite 的 C 工具链。在仓库根目录运行以下命令。第一条会在临时目录验证允许写入、基于版本更新和拒绝越界写入，第二条将命令安装到 Cargo 的标准位置。

```sh
cargo run --locked -p agentos-sdk --example embedded
cargo install --locked --path .
```

确认 Cargo 的命令目录已在 `PATH` 中。下面的例子只用临时目录，既不需要模型账号，也不会扫描其他项目。`otter` 是示例 Agent 名称，可以自行替换。

```sh
base="$(mktemp -d)"
mkdir -p "$base/project/out"
agent_demo() { agentos-runtime --home "$base/state" "$@"; }
agent_demo register demo "$base/project" --agent otter --read --write out
agent_demo context demo --agent otter --task trial
printf '%s' '{"read":true,"write":["out"]}' | agent_demo plan demo --agent otter --task trial
printf '%s' hello | agent_demo put demo out/hello.txt --agent otter --task trial
agent_demo read demo out/hello.txt --agent otter --task trial
agent_demo verify
```

预检应显示 `ready` 为真，读取结果包含 `hello`，日志校验通过且没有悬而未决的操作。接着可以故意写到授权目录之外。预期第一条返回 `write_outside_scope`，并且不会出现 `outside.txt`。

```sh
printf '%s' blocked | agent_demo put demo outside.txt --agent otter --task trial
test ! -e "$base/project/outside.txt"
agent_demo events --space demo --limit 5
agent_demo dashboard
```

最后一条会返回离线快照路径。快照中有本机数据，请保存在本地。桌面环境可以运行 `agent_demo console --open` 打开交互控制台，用 Ctrl+C 停止。示例中的 `agent_demo` 仅在当前终端生效，始终使用隔离的测试数据。

## 接入日常工作

| 用途 | 命令 | 行为 |
| --- | --- | --- |
| Agent 管理 | `agentos-runtime agents` | 识别 Codex、Claude Code、Antigravity CLI、Pi、Oh My Pi。默认登记已发现的客户端，手动注销后重新扫描也保留选择。 |
| 项目空间 | `agentos-runtime projects --root "$HOME/src"` | 请替换成实际目录。按 Git 公共目录聚合主仓库和工作树。首次不指定根目录时会扫描可读本地卷。 |
| 系统资源 | `agentos-runtime inventory` | 查看存储、工具、环境和网络。主动检测需要本机[目标清单](examples/catalog.example.json)和显式的 `--probe`。 |
| 可视化 | `agentos-runtime console --open` | 左侧按机器系统、Agent 和项目分组。展开项目即可查看各工作树的权限、操作和产物。 |
| 事件核验 | `agentos-runtime verify` | 检查本地事件顺序和摘要，列出只有开始记录的操作。 |

每次扫描会替换本机项目索引。工具自身和临时仓库默认隐藏，用 `--view all` 可查看。发现仓库、登记客户端和授予工作区权限分别处理。上表的命令使用默认状态库，不会混入上面的临时示例。

## 哪些操作能被控制

- Agent 通过 `AgentSession` 或 `agent_demo mcp demo --agent otter --task trial` 调用受控工具。策略会在每次请求时重新核对。
- 客户端原生工具可以通过 Hook 接入。用 `agentos-runtime integration codex` 查看模板，核对后按客户端要求配置并信任。模板生成命令不会改动客户端设置。
- 工作区外的操作可以用 `report` 主动补报。记录保留来源，便于分辨操作是经过受控入口、由客户端观察，还是由 Agent 主动说明。

Hook 能否拦截取决于客户端。一次终端调用可能启动多个子进程，文件和网络行为没有逐项回调。当前版本不能拦截整台机器的所有操作。使用前请查看[安全边界](SECURITY.md)，优先在专用工作区验证。

欢迎按[贡献说明](CONTRIBUTING.md)接入新的客户端和系统适配器。个人配置、凭证、真实项目清单和日志只留在本地。

[MIT 许可证](LICENSE)
