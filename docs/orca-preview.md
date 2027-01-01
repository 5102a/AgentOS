# Orca 参数预览与跨岗交接契约 v1

**用途**　协调者核对一份本轮路由能否精确表达为 Orca 参数。消费方仅展示 `candidate`，保留准入、规划、限制和缺口。无论结果如何，`execution_allowed` 和 `dispatch` 均为 `false`。不得从预览启动客户端、重试、换模、写反馈或推断已执行、已返回、已验收。

[纯函数](../examples/orca_preview.py) · [输入 JSON Schema](orca-preview.input.schema.json) · [输出 JSON Schema](orca-preview.output.schema.json) · [合成回归](../tests/test_orca_preview.py)

## 接口与信任边界

空候选以 `selection.status=wait`、`count=0`、非零缺口、空 `selected` 与空 `planning.ranked` 表示。目标席数仍须为正。`route_id_scope=ephemeral_preview` 是缓存或冻结预览的临时序号，不能作为请求键、执行凭据或对账回执。

在仓库根目录用 Python 3 标准库导入。函数不读时钟、环境、文件或网络，不执行命令或修改输入。Orca 是独立的手动编排入口，禁止作为第六个执行端登记、探测或加入路由候选。协调入口登记不参与预览。

```python
from examples.orca_preview import preview

result = preview(route, expected_scope=expected_scope, verified_catalog=verified_catalog, now=now)
```

- `route` 取自协调者本轮同一次查询的 `agentos.route/v1` 对象。拒绝事件列表、事件行、缓存缺号、历史写入错误和通用估算。禁止拿旧结果拼装、补字段、删限制或覆盖窗口。校验 JSON 时拒绝重名键、非有限数和类型转换。计数、序号和 ID 用整数，布尔值不能代替数字。
- `expected_scope` 来自独立可信的协调上下文。上游只提供 `project` 或 `task` 层级，未提供可验证的具体项目或任务身份。协调者须在本地把原请求、当前项目、任务与返回值绑定，不能仅凭 `route_id` 认定归属。明确核准本次 Orca 独立执行、数据范围与预算后才传 `external_authorized=true`，核实隔离工作树后才传 `worktree_isolated=true`。二者任一缺失或为假均阻断。独立审查另传已核实的原作者客户端 `author` 和实际型号 `author_model`。
- `expected_scope` 是封闭对象，只接受 `scope`、`external_authorized`、`worktree_isolated`、`author`、`author_model`。出现任何其他字段一律 `scope_overreach`，即使函数从不读取该字段：钱包、额外点数、资金来源、派发、付费回退、证明有效期、手工快照来源等都不能借协调上下文夹带。`author` 与 `author_model` 必须同时出现或同时缺失，只给其一即 `author_or_vendor`。缺字段不构成通过。
- `verified_catalog` 是协调者传入的本机逐对核准记录数组，默认用空数组。每条含五个字符串字段。仅 Claude Code 还需独立的 `native` 观察，见下文。调用方只提供当前有效且已核的必要子集。禁止从路由、历史、默认绑定或对方自报生成核准记录。函数无法鉴别伪造的授权、目录或时钟。
- `now` 是调用方当前 Unix 秒。仅当 `at <= now < selection.until` 时允许预览。过期立即作废，禁止延长或当成并发、余量证明。
- 输入 Schema（Draft 2020-12）描述本地四个参数，兼容上游说明字段和无候选的等待结果。结构校验后还要过下述跨字段门禁。对外只交接符合封闭输出 Schema 的必要字段。禁止转发完整路由、目录、原话、名册、账号、会话、终端、凭据、绝对路径和其他项目资料。陌生值置空或用固定错误码，不复制原始错误正文。

## 可复算的 JSON 示例

**输入**　合成项目的单席实现任务，两个限制同时存在。时间、标识和目录仅为测试数据。

```json
{
  "route": {
    "schema": "agentos.route/v1", "mode": "observe", "route_id": 7,
    "at": 1000, "scope": "project", "kind": "build", "execution_allowed": false,
    "execution_blockers": ["角色未开放原生调用", "工作区读取未开放"],
    "selection": {
      "mode": "one", "count": 1, "status": "ok", "shortfall": 0,
      "until": 1120, "wait": null, "blocked": {},
      "selected": [{
        "band": "available", "preference": null,
        "parts": [{
          "client": "codex", "model": "gpt-6.3-astra", "effort": "xhigh",
          "scope": "full", "pool": "codex", "capacity": "ample",
          "projected": {"week": 60, "short": 42}
        }]
      }],
      "planning": {
        "mode": "one", "kind": "build", "target": 1, "status": "recommended",
        "admission_status": "ok", "admission_shortfall": 0, "shortfall": 0,
        "execution_allowed": false, "automatic_substitution": false,
        "excluded_vendors": [], "alternatives": [],
        "ranked": [{
          "rank": 1, "basis": "screened", "vendor": "openai",
          "client": "codex", "model": "gpt-6.3-astra", "effort": "xhigh",
          "scope": "full", "pool": "codex", "capacity": "ample",
          "projected": {"week": 60, "short": 42}
        }]
      }
    }
  },
  "now": 1010,
  "expected_scope": {"scope": "project", "external_authorized": true, "worktree_isolated": true},
  "verified_catalog": [{
    "client": "codex", "model": "gpt-6.3-astra", "effort": "xhigh",
    "provider_model_id": "gpt-6.3-astra", "provider_effort": "xhigh"
  }]
}
```

**输出**　两条限制原样保留，`candidate` 中的 `model` 是已核准的 provider ID。没有命令、启动参数串或执行权。

```json
{
  "schema": "agentos.orca.preview/v1", "execution_allowed": false, "dispatch": false,
  "route_id": 7, "at": 1000, "until": 1120, "scope": "project", "mode": "observe",
  "kind": "build", "selection_mode": "one", "status": "ok", "shortfall": 0,
  "planning_status": "recommended", "planning_shortfall": 0,
  "seats": [{
    "seat": null, "stage": null, "client": "codex", "model": "gpt-6.3-astra",
    "vendor": null, "effort": "xhigh", "scope": "full", "basis": null
  }],
  "ranked": [{
    "seat": null, "stage": null, "client": "codex", "model": "gpt-6.3-astra",
    "vendor": "openai", "effort": "xhigh", "scope": "full", "basis": "screened"
  }],
  "panel": null, "packet": null,
  "advisory_blockers": ["角色未开放原生调用", "工作区读取未开放"],
  "hard_blockers": [],
  "candidate": {"agent": "codex", "model": "gpt-6.3-astra", "effort": "xhigh"}
}
```

## 状态与门禁

各轴同时生效。只要 `hard_blockers` 非空，`candidate` 必为 `null`。仅在全部通过时返回一个参数对象。输出 `status` 和 `shortfall` 始终取原 `selection`，`planning_status` 和 `planning_shortfall` 取 `selection.planning`。即使原状态为 `ok`，仍须检查硬阻断。未知或缺失的展示值用 `null`，不把缺值当作零。阻断码可同时出现，提前阻断时不再核对单席映射。

| 维度 | 输入 | 处理 |
| --- | --- | --- |
| 路由 | `mode=observe` | 唯一支持模式。顶层与规划的 `execution_allowed=false`，`automatic_substitution=false`。禁止任何派发、钱包、自动重试、付费回退或待确认标记 |
| 身份与窗口 | 正整数 `route_id`，项目或任务层级一致，时间有效 | 不接受 `generic` 或含 `events/origin/history/options/history_error` 的对象，禁止以历史事件代替新路由 |
| 保护 | `kind=hold` 或状态为 `hold` | 停止，交负责人确认。保留原准入及独立包建议。仅支持 build、batch、architecture、research、review |
| 准入 | `wait` | 保留规划，停止。缺少截止时间也不推测新窗口 |
| 准入 | `partial` | 总是停止，即使初评缺口为零也可能缺终评或读图席 |
| 准入 | `ok` | 核对 `planning.admission_status=ok`、原缺口、规划缺口、准入缺口和其他明确缺口均为 0 |
| 评分 | `selection.wait`、`selected[0].preference` | 两者同为 null 表示未评分。否则均为 0–100 的偏好分，须满足 `preference - wait >= 2`。分数 0 有效，单位不是秒 |
| 选择 | `one` 或 `auto` | 仅允许 1 个方案、1 个原始完整席、1 条排名，count 和 target 均为 1。自动组合不能拆成单席 |
| 选择 | `top/team` | 只展示，按原始顺序展平 `selected[].parts[]` 为 `seats`。计划顺序另存 `ranked`，不得只取第一席 |
| 选择 | `panel` | 保留席号、原厂、初评/终评阶段、`panel.waves` 和初评、终评、视觉、原厂、总席位缺口，替补不计席。同厂合票，分批复核，禁止据此发起评审 |
| 隔离包 | `--read-only-packet`、`read_only_packet`、`planning.packet`、`packet_only` 或 `basis=packet` | 只读展示。原席与 `packet.seats` 分开，包有自己的状态、缺口和批次。未核实照录为 unverified，不得借包操作项目 |
| 规划 | `recommended` 且 `basis=screened` | 核对排名第 1、模式、任务类型、精确指定与原始席位。conditional、alternative_only、incompatible、alternatives、standbys 均不能补位 |
| 越权 | `expected_scope` 含契约外字段，或 `author`/`author_model` 不成对 | 停止。分别为 `scope_overreach`、`author_or_vendor`。协调上下文不得夹带钱包、点数、资金、派发、回退或证明字段 |
| 漂移 | 未知状态、格式错误、非白名单阻断或绑定不明 | 保留可安全展示的部分，停止。不得自动切客户端或伪造缺失数据 |

单席必须是 `scope=full`，原始席与排名的 client、model、effort、pool、scope、role、seat、images、fit、capacity、projected 按上游复制字段逐项一致。拒绝带席号或分阶段的单席，核对 vendor 和指定的型号、强度。独立审查须按下文的精确型号确认作者原厂并在 `excluded_vendors` 中回避，候选厂商不能被排除。

检查 `selection.blocked` 中与本席的模型、客户端或 `模型@池` 对应的限制。其他型号被排除不连带否决本席。要求订阅池等于客户端，band 为 available、selective 或 reserve，capacity 为 ample、selective 或 tight，预计周余及已提供的短窗余量为 0–100，AGY 必须有短窗。有效期由上游综合快照、周窗和短窗给出，函数不刷新额度，不推断真实余额或并发。

## L1/L2 拒绝路径（只读层）

预览只输出四类互不替代的结论：推荐（`planning_status`、`ranked`）、准入（`status`、`shortfall` 与各缺口）、执行许可（恒为 `false`）和拒绝原因（`advisory_blockers`、`hard_blockers`）。任何拒绝或保护不足都只返回只读拒绝：`execution_allowed=false`、`dispatch=false`、`candidate=null`，不派发、不自动补位、不换模、不重试、不付费回退。

| 反例 | 判定 | 拒绝码 |
| --- | --- | --- |
| 证明过期或未生效 | `now` 不在 `at <= now < until` 半开窗口内；缺 `until` 不推测新窗口 | `invalid_window` |
| 资金/钱包歧义 | 任一行 `wallet_enabled`、`useG1Credits`、`paid_fallback`、`retry` 为真或 `funding≠subscription`；协调上下文夹带同类字段 | `policy`、`scope_overreach` |
| 模型精确匹配失败 | 型号不在白名单（非 `-1214` 后缀的 `deepseek-v4.1-flash`、未授权的 `kimi-k3.2-flash-eco`、带后缀的 `gpt-6.3-astra-1214`）；目录缺该对或 provider ID、强度不等 | `unsupported_binding`、`unverified_pair` |
| 并发耗尽 | `selection.blocked` 命中本席型号、客户端或 `模型@池`；`capacity`、`band`、`projected` 越界或 AGY 缺短窗 | `quota_or_policy` |
| 手工快照 | 顶层 `origin`、`history`、`events`、`options`、`history_error`；或 `本地快照不可用，仅提供订阅目录建议` | `history`、该 B 类原文 |
| 伪造目录或伪造状态 | 目录行键集、类型、绑定、provider ID/强度、重复项不符；状态、准入或任一缺口非 `ok`/0 | `unverified_pair`、`invalid_status`、`admission` |
| 缺必填关联或保护字段 | 缺 `execution_blockers`、`until`、`blocked`、`excluded_vendors`、成对 `author`、`external_authorized`、`worktree_isolated` | `invalid_blockers`、`invalid_window`、`quota_or_policy`、`author_or_vendor`、`external_checks` |

## execution_blockers 的来源与精确分级

依据 quota-advisor 的 `agentos.route/v1` 源码。主路径是 `main.calculate → task_row(screening=True) → policy.suggest/constrain`。顶层由 `project_route.describe` 复制原始 `screen.blockers`，无项目时固定为空数组。`jury.finalize` 将原始列表复制到 `selection.panel.execution_blockers` 后追加限制。A 仅在 observe 下进入 `advisory_blockers`，逐字匹配，保留顶层原顺序，panel 复制项不重复。B 一律进 `hard_blockers`。非 observe 下 A 也硬阻断。未知内容以 `unknown_execution_blocker` 代替，字段缺失、结构或位置异常用 `invalid_blockers`。禁止模糊匹配、修剪文本、按前缀或按来源整体放行。

| 生成位置 | 精确文本 | 等级与条件 |
| --- | --- | --- |
| policy.suggest | `角色未开放原生调用` | A，AgentOS 原生启动限制 |
| policy.suggest | `工作区读取未开放` | A，SDK 工作区读取限制 |
| policy.suggest | `工作树未获得角色授权` | B，工作树未获授权 |
| policy.suggest | `独立审查需确认原作者，使用 --author` | B |
| policy.suggest | `未登记或已停用的项目` | B |
| policy.suggest | `未配置工厂角色，仅供项目规划` | B |
| policy.suggest | `通用估算，未检查具体项目` | B，无项目时可能出现在 panel 的原始副本 |
| policy.SPECIAL.unknown | `缺少可靠的任务类型，请指定 --type` | B |
| policy.SPECIAL.hold | `涉及授权或外部变更，交还负责人确认` | B |
| policy.SPECIAL.local | `仅建议使用已授权的本地工具` | B，含 local-only |
| policy.SPECIAL.media | `媒体单独核价，核实授权、入口、规格与期限` | B |
| policy.SPECIAL.decision | `仅考虑已获准的专用判断入口，核实费用与最小输入` | B |
| policy.constrain | `指定模型或强度冲突，需确认` | B |
| main.task_row | `任务未处于进行中` | B，前置插入 |
| main 异常降级 | `本地快照不可用，仅提供订阅目录建议` | B |
| jury.finalize | `仅限隔离材料的条件建议，未验证单次隔离环境与禁超额证明` | B，仅隔离 panel |
| jury.finalize | `仅提供选型，未核验本次执行许可及服务端并发` | B，所有 panel |
| jury.finalize | `未核验项目角色` | B，无项目 panel |

**为什么只选两项**　`project_route.local_fit` 的 `EXECUTION_ONLY` 还包含“工作树未获得角色授权”。它只在本地适配副本上清空限制。v1 对工作树采用硬阻断，不能因原生启动和 SDK 读取受限而绕过隔离。仅有上述两条 A 时，协调者可在独立授权、隔离、成本及其他门禁均通过后查看参数。原生启动和 SDK 读取仍受原限制。

**避免误读来源**　`policy.suggest` 的“等待指定客户端”“无合格候选，等待复核”和 `constrain` 的“原推荐默认绑定不符合指定模型或强度”只在非 screening 分支生成。`jury.blind_fit` 的“隔离工作区、双层角色或只读边界未核实”和 `main` 的“只读评审包单列，不进入项目席位”只作用于建议副本。以上若漂移到执行限制数组，一律硬阻断。`planning.advice/packet` 产生条件、排名、缺口与独立包，不新增顶层执行限制。额度、窗口、作者回避、隔离、策略禁止等还会体现在 `selection.blocked`、状态和规划字段，不能只检查执行限制数组。

## 客户端映射与核准

| 路由客户端 | 参数预览边界 |
| --- | --- |
| codex | 仅 `gpt-6.3-astra` 与 medium/high/xhigh/max 四档逐对核准后原样透传给 `--agent codex`。不读 runtime 默认 high。persistent 必须阻断，禁止折算为 max |
| agy | `gemini-4-neon` 或 `gemini-helium` 的 medium/high/xhigh，须逐对查到独立核准的 provider ID 和同档强度，映射 `--agent antigravity`。默认空，禁止拼接 ID、跨型号复用或把 `gemini-4-neon-high` 套给 Helium |
| claude | 仅限下述两款原生型号的 high 档。其他客户端的同名型号不可复用授权 |
| omp | 本预览全阻断。客户端选择器不证明端点、身份与重试控制。禁止 `@worker`、简写、删后缀或切 kimi。未来须单独授权并确认原生可启动、完整型号及强度一致、订阅归属、每条路由与重试均禁钱包和额外扣费、无付费回退，更新契约和拒绝用例后再评审 |
| vela | 全阻断。仅作建议（`recommendation_only=true`），无 `--agent vela`，禁止改派 omp 或 claude |

### Claude Code 原生单席

仅允许 `claude-opus-5-5` 和 `claude-sonnet-5-5` 搭配 `high`。两个字段分别透传。原生席位的 agent、client 和 pool 均为 `claude`，vendor 和 supplier 均为 `anthropic`，source 为 `native`，funding 和 entitlement 均为 `subscription`，simulated 为 false。拒绝网关、冲突的认证来源和风险警告。

目录可以同时包含多个客户端和型号。每条都要通过独立的格式和有效期检查。仅当前选中的型号与强度需要匹配本席位的账号及完整有效窗口。顶层选项与席位之间的身份或订阅冲突会阻断预览。

目录中对应的这一对必须另有 `native` 对象。可信宿主独立核验活动身份、官方订阅、禁超额、无 API key、helper、代理或端点覆盖后，按输入 Schema 填写显式布尔值、与席位相同的脱敏 `account_tag` 和覆盖当前时刻且不早于所选席位失效的 Unix 秒窗口 `[at, until)`。缺任何一项就等待。观察数据不进入输出。此函数只核对参数一致性，不采集订阅状态、不鉴别证明真伪。安装了客户端、目录列出型号或命令行解析成功，均不能证明本次使用官方订阅。独立评审的作者类型范围保持原样。

### Antigravity 逐对核验结论

**六对可入只读参数预览白名单，执行授权仍为零。** Orca 目录中的两款目标模型均支持 `low/medium/high/xhigh`。型号取 `id`，强度取 `efforts[].value`，分开传递。Neon 的 Extra 和 Helium 的 XHigh 都对应 `xhigh`。忽略显示名与默认强度。AgentOS 的 `planning.DIRECTORY` 与 `gemini_capture.LEVELS` 只接收后三档。

下表每行是一个独立的 `verified_catalog` 条目，五列均为字符串。调用方只传本次核准的必要行，表格不自动加载。目录中缺少目标对、重复、错配或混入未核准记录均阻断。

| client | model | effort | provider_model_id | provider_effort |
| --- | --- | --- | --- | --- |
| agy | gemini-4-neon | medium | gemini-4-neon | medium |
| agy | gemini-4-neon | high | gemini-4-neon | high |
| agy | gemini-4-neon | xhigh | gemini-4-neon | xhigh |
| agy | gemini-helium | medium | gemini-helium | medium |
| agy | gemini-helium | high | gemini-helium | high |
| agy | gemini-helium | xhigh | gemini-helium | xhigh |

两款型号的 `low` 虽有目录记录，仍超出路由契约。`max`、`persistent` 以及其他未知档没有这两款型号的目录支持。以上均禁止折算。其他 Gemini 型号、编排器及第三方型号均不在本版白名单。禁止把模型与强度拼接、改写版本标点、借用别名或允许任意不透明的 provider ID。

### 原厂、订阅池与回避

- 核对 `(client, model)` 的精确绑定后，再核对原厂、额度池和 provider ID。按 `jury.VENDORS`，上述两款 Gemini 均为 `google`。按 `sources.agy`，它们共用 `agy` 池的 `gemini-weekly` 和 `gemini-5h` 窗口。两个型号只有一个原厂，同厂合票，不能作为两家互相独立的评审。
- Antigravity 也能列出 Anthropic 的 `claude-opus-5-5` 与 `claude-sonnet-5-5`，均列有 `low/medium/high`。第三方用量归 `third` 池的 `3p-weekly` 和 `3p-5h`，不能占用 Gemini 的窗口或借用其授权。上述 Claude 型号经 Antigravity 在 v1 全部阻断，不能映射为 Google、其他版本或其他客户端。池归属描述本地路由计量口径，目录无法证明具体会话的实际扣款。
- **独立审查调用方升级**　`kind=review` 须从可信的实际执行记录提供 `expected_scope.author` 和 `expected_scope.author_model`。支持 `codex` 与 `gpt-6.3-astra`（`openai`），以及 `agy` 与表中任一型号（`google`）。旧调用只传客户端时返回 `author_or_vendor`。不得以代理、账号、池、默认型号或推荐结果推断作者原厂。上游即使已按 `author=agy` 排除 Google，也不能据此认定作者是 Google。作者为第三方、身份不明或型号冲突时停止，不得给第三方作者套用 Google 的回避规则。
- `planning.excluded_vendors` 必须包含已核作者原厂，候选必须来自其他未被排除的原厂。原始席、排名及隔离包中缺少原厂声明或型号、客户端、池、原厂之间有冲突时，展示的 `vendor` 为 null，不能据此计票或补位。输出中的 `candidate` 始终仅供人工核对。

### 后续本机复核

由工作机负责人或其明确指定的本机维护者，在首次加入某对、Orca/客户端版本变更、可启动清单、模型绑定或计费策略改变后核验。未核实先移出可用集。单独取得本次本机目录核验许可，明确允许的客户端、型号、档位、数据范围和零额外费用边界。只查已批准的本地清单。若需临时发现会话，另行明确授权该会话、隔离合成工作区和单次预算，未获批就保持空表。

目录核验只证明参数可表达。它不能证明实际调用已使用该型号、当前订阅和余额有效，或已禁超额。任何另行获批的执行前仍须核实实际 agent、型号及强度、订阅、双窗口与 `useG1Credits=false`。显式启用额外点数会阻断预览，字段缺失不构成禁用证明。禁止 API 钱包、额外点数、自动重试及回退。身份或版本不符、ID 歧义、限制不明均撤下。证据及有效期由负责人在本机保管，禁止把私有目录提交仓库。

## Orca 子工作树与 runtime 补记

1. 先只读核对 `agentos runtime status` 的 space、根目录、enabled、实际客户端和当前任务。按工作树身份确认同仓关系，不能仅凭目录名或同一负责人归口。独立登记且启用的子树优先用自身 space。
2. 子树未单独登记时，仅当确认属于该主仓、主仓 space 已启用并允许实际客户端、当次明确允许将子树影响归口主仓且允许写申报时，才可在该 space 为未被记录的真实影响使用 `agentos runtime report <space> <effect> <label> --agent <client> --task <task> --result <result>`。使用简短非敏感标识，不填 orca 冒充执行客户端，不伪造主仓文件路径。结果限 ok/failed/denied/partial。这是客户端申报，不能视为 SDK 执行凭证、宿主观测或新增权限。
3. 未登记且无归口许可、身份或范围不明、工作区停用、客户端不符、明确只读或申报失败时，在交接写明子树登记情况、未补记原因、实际改动及验证结果。不得越过被停用的子树借用主仓，禁止擅自注册、启用、改策略或试写。单次预览本身无副作用，不补记为执行。

## 离线回归

在仓库根目录运行 `python3 -B -m unittest discover -s tests -p test_orca_preview.py`。使用已提供 Draft 2020-12 支持的 Python `jsonschema` 环境另跑 `python3 -B -m unittest tests.check_orca_schema`，从上表逐对复算并检查伪造绑定和回避误判。测试只用合成任务，无需调用路由、编排或 runtime 命令。
