# 公共关联字段 E（`agentos.correlation/v1`）

**用途**　`decision-receipt/v1`、`resource-lease/v1`、`action-receipt/v1` 三包共用的关联与审计字段集合。同一任务的建议、本机资源租约与动作结果靠这组字段串联；接收方离线即可检测跨任务串接、错序、重放、过期、撤销、未知版本、断链与冒充 broker。

**机器契约**　[`correlation-v1.schema.json`](correlation-v1.schema.json)（Draft 2020-12，封闭对象）。三包各自把下列字段**平铺在顶层**，并用自己的 `additionalProperties: false` 封闭；字段名与语义不得改写。

## 字段清单

| 字段 | 类型 | 约束 | 语义 |
| --- | --- | --- | --- |
| `schema_version` | string | 固定 `agentos.correlation/v1` | E 自身版本。破坏性变更升 `v2`，不得原地改语义 |
| `contract` | string | `decision-receipt/v1` \| `resource-lease/v1` \| `action-receipt/v1` | 本回执所属契约包；与包内 Schema 的 `contract` 常量一致 |
| `receipt_id` | string | `^[a-z][a-z0-9._-]*$`，2–64 | 本回执唯一标识。同一接收方上下文中重复即重放 |
| `correlation.project_id` | string | identifier | 项目身份。不透明短标识，禁止路径或账号 |
| `correlation.run_id` | string | identifier | 本轮运行身份 |
| `correlation.task_id` | string | identifier | 任务身份。跨任务串接的唯一判据 |
| `correlation.dispatch_id` | string | identifier | 派发身份（一次派发可含多张回执） |
| `correlation.sequence` | integer | 1–1000000 | 同一 `(project_id, run_id, task_id)` 内的单调序号，从 1 起 |
| `correlation.parent_receipt_id` | string \| null | `sequence=1` 必须 null；`sequence>=2` 必须非 null | 上一张回执的 `receipt_id` |
| `correlation.parent_digest` | string \| null | 同上，非 null 时为 `sha256:<64 hex>` | 上一张回执的 `digest`，与父回执逐字节一致才接链 |
| `issued_at` | string | RFC 3339 **必须带时区** | 签发时刻 |
| `expires_at` | string | RFC 3339 **必须带时区** | 失效时刻。必须 `expires_at > issued_at` |
| `status` | string | `active` \| `revoked` | 回执状态。`revoked` 不得被消费 |
| `revoked_at` | string \| null | `status=revoked` 必须为 RFC 3339；`active` 必须 null | 撤销时刻 |
| `provenance.tier` | string | `policy` \| `broker` \| `observed` \| `reported` | 证据层级：`policy` 策略裁定、`broker` 本机 broker 签发、`observed` 宿主机观测、`reported` 客户端自报 |
| `provenance.issuer` | string | identifier | 发行主体标识 |
| `provenance.policy_ref` | string \| null | identifier | 策略裁定引用；仅 `policy` 层应非 null |
| `provenance.broker_id` | string \| null | identifier | broker 身份；仅 `tier=broker` 允许非 null |
| `provenance.broker_digest` | string \| null | `sha256:<64 hex>` | broker 身份摘要；仅 `tier=broker` 允许非 null |
| `digest` | string | `sha256:<64 hex>` | 内容摘要：去掉 `digest` 字段后按 `json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)` 编码 UTF-8 求 SHA-256 |

## 离线核验规则（接收方必须实现）

按顺序判定，命中即拒收，错误码见各包 README：

1. **未知版本**　`schema_version != agentos.correlation/v1` 或 `contract` 不在支持集合 → `unknown_version`。
2. **结构与封闭**　Draft 2020-12 校验失败；出现未声明字段 → `unknown_field`；命中防泄露模式 → `privacy_leak`；其余 → `schema`。
3. **跨任务串接**　`correlation.project_id / run_id / task_id` 与接收方本轮可信上下文不一致 → `cross_task`。
4. **错序**　`sequence` 小于上下文已消费的最大序号、`expires_at <= issued_at` 或 `issued_at` 晚于核验时刻 → `out_of_order`。
5. **重放**　`receipt_id` 已在本上下文消费过 → `replay`。
6. **过期**　核验时刻 `>= expires_at` → `expired`。
7. **撤销**　`status == revoked` 或 `revoked_at` 非 null → `revoked`。
8. **断链**　`sequence >= 2` 而缺父引用，或 `parent_digest` 与上下文父回执摘要不一致，或父回执未知 → `broken_chain`。
9. **冒充 broker**　`tier != broker` 却携带 `broker_id` / `broker_digest`；或 `tier == broker` 但 `broker_id` 不在可信锚点、或 `broker_digest` 与锚点不符 → `broker_spoof`。
10. **内容摘要**　重算 `digest` 不一致 → `digest_mismatch`。

## 防泄露约束

`safe_text`（自由文本，如拒绝原因明细）禁止：绝对路径（`/Users/`、`/home/`、`/private/`、`/var/`、`/tmp/`、`/opt/`、`/etc/`、`/Volumes/`、`C:\`）、`~/`、密钥类词（api key / token / secret / password / credential / bearer / authorization）、私钥与常见凭据前缀。回执内不得出现原始私密会话、账号、终端输出；未知值用固定错误码或 `null` 表达。

## 演进

新增**可选**字段仍属破坏性变更（对象封闭），须另起大版本 `agentos.correlation/v2` 并同步三包。`v1` 消费者遇到未知 `schema_version` 一律拒收，不得降级猜测。
