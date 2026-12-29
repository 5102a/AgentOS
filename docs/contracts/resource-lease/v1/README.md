# resource-lease/v1

**用途**　一张可离线核验的**本机受管资源租约回执**：记录「谁、在什么代次、独占哪个本机资源、从何时到何时、以哪个幂等键」取得或释放租约，并用公共关联字段 [E](../../common/correlation-v1.md) 与同一任务的 `decision-receipt/v1`（裁定）、`action-receipt/v1`（动作结果）串联。

**边界**　租约只描述**本机受管资源的占用权**，不启动客户端、不派发、不写反馈、不含命令参数串。**租约绝不替代 SDK 权限**：`lease.grants_sdk_permission` 是常数 `false`，任何写操作仍须走既有 SDK 授权路径；持有租约不等于获准调用任何外部接口。

## 文件

| 文件 | 作用 |
| --- | --- |
| `resource-lease.v1.schema.json` | Draft 2020-12 封闭对象 Schema（`additionalProperties: false`） |
| `manifest.json` | 本包核心文件与全部样本的 SHA-256 摘要，离线可复算（回滚锚点） |
| `fixtures/index.json` | 样本索引：核验上下文 + 每例的预期结果码 |
| `fixtures/positive-*.json` | 合法正例（有效租约、幂等释放回执、合规撤销回执） |
| `fixtures/negative-*.json` | 对抗反例（串接、错序与跳号、分叉挂旧父、自环、非法日历时间戳、代次倒退、重放、幂等冲突、过期、撤销、未知版本、断链、冒充 broker、`policy` 层缺 `policy_ref`、越权声称 SDK 权限、未知字段、路径/凭据泄露、TTL 越界、双占、摘要不符） |

## 顶层字段

E 的十个字段（`schema_version`、`contract`、`receipt_id`、`correlation`、`issued_at`、`expires_at`、`status`、`revoked_at`、`provenance`、`digest`）按 [correlation-v1.md](../../common/correlation-v1.md) 原样平铺在顶层，语义不得改写；本包把 `contract` 固定为 `resource-lease/v1`。第 11 个字段是 `lease`。

E 的 `status` 只有 `active` / `revoked` 两值，租约生命周期状态放在 `lease.state`，两者由 Schema 内的结构级门禁锁死（见下）。

### `lease`（封闭对象，全部必填，除 `reason`）

| 字段 | 类型 | 约束 | 语义 |
| --- | --- | --- | --- |
| `lease_id` | string | identifier | 租约身份。同一 `lease_id` 的 `fencing_token` 必须严格递增 |
| `scope.resource_type` | string | `local_build_slot` \| `local_simulator` \| `local_device` \| `local_workspace_lock` | **仅限受管本机资源**；远端/云资源不在本契约范围 |
| `scope.resource_id` | string | identifier（`^[a-z][a-z0-9._-]*$`） | 脱敏资源标识。**禁止绝对路径**、账号、主机名 |
| `scope.exclusive` | boolean | — | 是否本机独占。`true` 时同资源时间重叠的第二个 `active` 租约即双占 |
| `scope.holder` | string | identifier | 持有主体标识（不透明短标识） |
| `fencing_token` | integer | 1–1000000000 | **代次栅栏**：同一 `resource_id` 上严格单调递增；陈旧持有者复用旧值一律拒收 |
| `generation` | integer | 1–1000000000 | 租约代次：同一资源的租约代数，严格单调递增 |
| `ttl_seconds` | integer | 1–86400 | 租约时长上限 24h；越界即 `schema` |
| `acquired_at` | string | RFC 3339 带时区 | 取得时刻。**必须等于 `issued_at`** |
| `idempotency_key` | string | 8–128，`^[a-z0-9][a-z0-9._:-]*$` | 幂等键。同一键必须绑定同一授予参数（`lease_id`/`scope`/`fencing_token`/`generation`/`ttl_seconds`/`acquired_at`），否则 `idempotency_conflict` |
| `state` | string | `active` \| `released` \| `expired` \| `revoked` | 生命周期状态 |
| `released_at` | string \| null | `released` 必须为 RFC 3339；其余状态必须 null | **释放时刻**，与撤销时刻 `revoked_at` 严格区分 |
| `decision_receipt_id` | string | identifier（非 null） | 授权本次占用的 `decision-receipt/v1` 回执标识；接链另由 E 的 `parent_receipt_id` + `parent_digest` 保证 |
| `grants_sdk_permission` | boolean | **常数 `false`** | 权限隔离声明：租约不授予任何 SDK 权限 |
| `reason` | string \| null | `safe_text` \| null | 可选说明；不得含路径、密钥类词或凭据前缀 |

### 结构级门禁（Schema 内 `if/then`）

- `lease.state = revoked` ⇒ 顶层 `status = revoked`、`revoked_at` 为 RFC 3339、`lease.released_at = null`。
- `lease.state ∈ {active, released, expired}` ⇒ 顶层 `status = active`、`revoked_at = null`。
- `lease.state = released` ⇒ `lease.released_at` 为 RFC 3339；`active` / `expired` / `revoked` ⇒ `released_at = null`。

### 接收方必须实现的时间与代次规则（语义级）

- **时间合法性**：`issued_at`、`expires_at`、`revoked_at`（非 null 时）、`lease.acquired_at`、`lease.released_at`（非 null 时）与接收方核验时刻必须是**合法日历** RFC 3339 时刻：格式严格（大写 `T`、无空格、显式 `Z` 或 `±HH:MM` 时区），且真实月/日/时/分/秒并在 `datetime` 可表示范围内。任一非法（如 `2027-13-45T99:99:99Z`、`2027-02-30T11:00:00Z`、`2027-01-15 12:00:00+00:00`、缺时区，或 `0001-01-01T00:00:00+00:01` 这类时区偏移越界极值）→ `schema`，**fail-closed：不崩溃、不当作零值或过期处理**，且不进入任何时间比较。
- **关联链**：上下文提供 `last_sequence` 时它必须是 `>= 0` 的整数（`bool`、浮点、字符串、负数一律 `schema`），且必须 `sequence == last_sequence + 1`（回退**与跳号**均 `out_of_order`）；`parent_receipt_id == receipt_id`（自环）、上下文提供 `last_receipt_id` 时 `parent_receipt_id != last_receipt_id`（分叉挂旧父）均 `broken_chain`。
- `provenance.tier = policy` 时 `policy_ref` 必须非 null（公共 Schema `if/then` 强制），否则 `schema`。
- `acquired_at == issued_at`，且 `expires_at - issued_at == ttl_seconds`；否则 `ttl_mismatch`。（`expires_at <= issued_at` 仍先按 E 判 `out_of_order`。）
- **代次防双占**：上下文按 `resource_id` 记录已见最大 `fencing_token` / `generation`，按 `lease_id` 记录已见最大 `fencing_token`。回执值必须**严格大于**这些锚点，否则 `stale_generation`——陈旧持有者无法靠复用旧代次继续占用。
- **上下文形状 fail-closed**：`active_leases` 条目的 `acquired_at` / `expires_at` 不是合法 RFC 3339 时刻，或 `resource_anchors` / `lease_anchors` 的 `fencing_token` / `generation` 不是整数（`bool`、浮点、字符串、null 均算）→ `schema`，不得跳过对应检查后放行。
- **并发双占**：`state=active` 且 `scope.exclusive=true` 时，若与上下文中另一张同 `resource_id`、不同 `lease_id` 的 `active` 租约时间窗口重叠，判 `double_occupancy`。
- **幂等释放**：同一 `idempotency_key` + 同一授予参数指纹 = 幂等重复，接收方按 `accept` 处理并不得二次扣减/二次占用；同一键 + 不同参数 = `idempotency_conflict`。
- **过期**：`lease.state = expired` 或核验时刻 `>= expires_at` ⇒ `expired`（生命周期回执须由上下文显式 `accept_expiry` 放行）。
- **撤销**：`status = revoked` 或 `revoked_at` 非 null ⇒ `revoked`；只有上下文显式 `accept_revocation` 且 `lease.state = revoked` 时，撤销回执本身才作为合法生命周期回执被接受。
- **不得当作持有凭证**：消费者若要据回执主张「此刻仍持有资源」，必须以 `require_active` 上下文核验，`state != active` 一律 `lease_not_active`。

## 错误码

接收方按 [correlation-v1.md](../../common/correlation-v1.md) 的顺序核验，命中即拒收；E 的十个码原样沿用，本包新增六个：

| 码 | 触发 |
| --- | --- |
| `unknown_version` | `schema_version` / `contract` 不在支持集合（如 `resource-lease/v2`） |
| `sdk_permission_claim` | `lease.grants_sdk_permission` 声称为 `true`（越权声称替代 SDK 权限） |
| `unknown_field` | 出现未声明字段（封闭对象被破坏） |
| `privacy_leak` | 命中公共 `safe_text` 防泄露模式：绝对路径（含 `file:///Users/…`、`path:/Users/…`、`(/Users/…)`、Windows 盘符 `C:\` / `C:/`）、密钥类词、凭据模式（`sk-`、`ghp_`、`xoxb-`、`AKIA…`、`passwd=`） |
| `schema` | 其他 Draft 2020-12 结构或跨字段门禁失败（含非受管 `resource_type`、`ttl_seconds` 越界、`sequence>=2` 缺父引用、`tier=policy` 缺 `policy_ref`、`lease.grants_sdk_permission` 不是布尔 `false`（`0`、`0.0`、`null`、字符串、缺字段））；`issued_at` / `expires_at` / `revoked_at` / `acquired_at` / `released_at` / 接收方 `now` 不是合法日历 RFC 3339 时刻（含缺时区），或上下文形状非法（见上）时也归此码，**fail-closed，不崩溃** |
| `cross_task` | `project_id` / `run_id` / `task_id` 与本轮可信上下文不一致 |
| `out_of_order` | 上下文提供 `last_sequence` 时 `sequence != last_sequence + 1`（回退或跳号）、`expires_at <= issued_at`、`issued_at` 晚于核验时刻 |
| `replay` | `receipt_id` 已消费过 |
| `expired` | 核验时刻 `>= expires_at`，或 `state=expired` 且未放行生命周期回执 |
| `revoked` | `status=revoked` 或 `revoked_at` 非 null（且未放行撤销回执） |
| `broken_chain` | 自环（`parent_receipt_id == receipt_id`）、缺父引用、父摘要不符、父回执未知，或上下文提供 `last_receipt_id` 时挂载了旧父回执（分叉） |
| `broker_spoof` | 非 `broker` 层携带 broker 身份，或 `broker` 层身份/摘要不在可信锚点 |
| `ttl_mismatch` | `acquired_at != issued_at` 或窗口长度不等于 `ttl_seconds` |
| `lease_not_active` | 消费者要求持有凭证，但 `state != active` |
| `stale_generation` | `fencing_token` / `generation` 未严格大于上下文锚点（旧持有者复用） |
| `idempotency_conflict` | 同一 `idempotency_key` 绑定不同授予参数 |
| `double_occupancy` | 同资源、独占、时间重叠的第二个 `active` 租约 |
| `digest_mismatch` | 重算 `digest` 不一致 |

## `digest` 算法

去掉 `digest` 字段后，对其余对象做 `json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)`，UTF-8 编码求 SHA-256，写作 `sha256:<64 hex>`。核验方必须重算，不得信任回执自报。

## 兼容与演进

- **非破坏性**：无。对象封闭，新增字段即破坏性变更。
- **破坏性变更**：另起大版本（`resource-lease/v2` 与 `agentos.correlation/v2`），与 v1 并存；不得原地改字段名、语义、枚举或门禁。
- **未知版本**：一律拒收（`unknown_version`），禁止降级猜测或忽略版本字段。
- **回滚指针**：`manifest.json` 是回滚锚点。消费者升级前记录当前 `manifest.json` 的摘要；出现拒收异常时回退到上一版摘要对应的包并重跑离线测试，不得就地修改样本或摘要。
- **与 5L（本机资源锁）的关系**：5L 只负责本机加锁与解锁动作，锁状态必须能映射到本契约的 `lease_id` / `fencing_token` / `state`；5L 不得自行放宽代次单调性，也不得据锁成功推断 SDK 权限。

## 消费者验收步骤（四个个人工具项目通用）

1. 复算 `manifest.json` 全部摘要，不一致即停用本包。
2. 用 Draft 2020-12 校验器加载 `resource-lease.v1.schema.json`（外部 `$ref` 指向 `../../common/correlation-v1.schema.json` 的 `$id`），跑 `fixtures/index.json` 全部样本：正例全过，反例按 `expect` 拒收。
3. 接入方按上表顺序实现语义核验，并提供本轮可信上下文：E 的六项（`project_id` / `run_id` / `task_id`、核验时刻、`last_sequence`、已消费 `receipt_id`、父回执摘要表、可信 broker 锚点，以及按需的 `last_receipt_id`）加本包四项（`resource_anchors`、`lease_anchors`、`idempotency`、`active_leases`），以及按需的 `require_active` / `accept_revocation` / `accept_expiry`。
4. 只展示租约与关联键；**不得把租约当作 SDK 授权或写操作凭证**，不得据 `state=active` 推断任何外部调用已获准。
5. 保留拒收码与 `receipt_id` 以便复核；不得把原始回执正文外发给无关项目。

## 离线测试

仓库根目录：`python3 -B -m unittest discover -s tests`。校验器与测试为纯标准库；装有 `jsonschema` 的环境（如 `/tmp/aos-schema-venv`）会额外做 Draft 2020-12 元 Schema 校验与全部样本交叉核对，并回归 `orca_preview` 与 `decision-receipt/v1` 既有测试。
