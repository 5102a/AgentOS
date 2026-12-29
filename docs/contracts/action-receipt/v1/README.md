# action-receipt/v1

**用途**　一张可离线核验的**动作结果回执**：记录「哪个动作、依据哪张裁定、是否占用受管资源、结果是否闭合、证据到哪一级」，并用公共关联字段 [E](../../common/correlation-v1.md) 与同一任务的 `decision-receipt/v1`（裁定 `D`）、`resource-lease/v1`（租约 `L`）串联。

**边界**　回执只记录**脱敏的动作标识、相对路径模式与输出工件摘要**。禁止命令正文、参数串、凭据、原始会话与终端输出；禁止绝对路径（`/Users/`、`~/`、盘符）。回执不授予任何 SDK 权限，也不替代策略裁定。

## 文件

| 文件 | 作用 |
| --- | --- |
| `action-receipt.v1.schema.json` | Draft 2020-12 封闭对象 Schema（`additionalProperties: false`） |
| `manifest.json` | 本包核心文件与全部样本的 SHA-256 摘要，离线可复算（回滚锚点） |
| `fixtures/index.json` | 样本索引：核验上下文 + 每例的预期结果码 |
| `fixtures/positive-*.json` | 合法正例（broker 强控成功、broker 强控拦截、observed `pending`、reported `deny_requested`） |
| `fixtures/negative-*.json` | 对抗反例（串接、错序、重放、过期、撤销、未知版本、断链、冒充 broker、弱证据升级、`deny_requested` 冒充拦截、越权字段、泄露、摘要不符、陈旧 fencing） |

## 顶层字段

E 的十个字段（`schema_version`、`contract`、`receipt_id`、`correlation`、`issued_at`、`expires_at`、`status`、`revoked_at`、`provenance`、`digest`）按 [correlation-v1.md](../../common/correlation-v1.md) 原样平铺在顶层，语义不得改写；本包把 `contract` 固定为 `action-receipt/v1`。第 11 个字段是 `action`。

### `action`（封闭对象，全部必填）

| 字段 | 类型 | 约束 | 语义 |
| --- | --- | --- | --- |
| `action_id` | string | identifier | 动作身份。接收方上下文内重复即重放 |
| `action_kind` | string | `fixed_put` \| `offline_verify_run` \| `interactive_hook` \| `client_report` | 前两者为**强控动作**（只能由 broker 判定成败与拦截）；后两者为宿主机观察与客户端申报 |
| `evidence_tier` | string | `policy` \| `broker` \| `observed` \| `reported` | 动作自述的证据层级，**必须与 `provenance.tier` 完全一致** |
| `decision_receipt_id` | string | identifier | 依据的 `D` 回执标识（必填，缺一即断链） |
| `lease_receipt_id` | string \| null | identifier | 强控资源动作关联的 `L` 回执；非 null 时 `fencing_token` 必填 |
| `fencing_token` | integer \| null | 1–1000000000 | 租约代次令牌；不得小于上下文锚点 |
| `outcome` | string | `succeeded` \| `failed` \| `denied` \| `deny_requested` \| `pending` \| `unknown` | 结果状态（见下） |
| `resolved_at` | string \| null | RFC 3339 | 闭合时刻；`pending` / `unknown` 必须 null，其余必须非 null |
| `strong_audit` | boolean | — | 是否可作强审计证据（门禁见下） |
| `enforcement_confirmed` | boolean | — | 是否**已由 broker 确认拦截**；仅 `outcome=denied` 且 broker 层可为 true |
| `artifact_digests` | array | `sha256:<64 hex>`，唯一，≤32 | 输出工件摘要，不含路径与内容 |
| `path_patterns` | array | 相对路径模式，唯一，≤32 | 禁止绝对路径、`~/`、盘符与 `../` |
| `reason` | string \| null | `safe_text` | 脱敏原因；未知用 null 或错误码表达 |

## 四级证据边界（红线）

| tier | 谁签发 | 可声称什么 | 绝不能声称 |
| --- | --- | --- | --- |
| `policy` | 策略裁定 | 裁定结论、引用 `policy_ref` | `strong_audit`、broker 强控成功/拦截 |
| `broker` | 本机 broker | 强控动作的 `succeeded` / `failed` / `denied`，锚定 `broker_id` + `broker_digest` 时可 `strong_audit: true` | 无锚点仍声称强审计 |
| `observed` | 宿主机观测（Hook） | 观测到的事实、`pending` / `unknown` | `strong_audit`、`enforcement_confirmed`、强控动作的成功或拦截 |
| `reported` | 客户端自报 | 客户端申报的结果、`deny_requested` | 同上 |

**防弱证据冒充强审计**（Schema 结构级门禁 + 离线校验器双重拒收）：

1. `evidence_tier != provenance.tier` → 结构拒收。
2. `strong_audit: true` 要求 `provenance.tier == broker` 且 `broker_id` / `broker_digest` 非空，且 `outcome ∈ {succeeded, failed, denied}`。
3. `enforcement_confirmed: true` 要求 `tier == broker`、`outcome == denied`、`strong_audit == true`。
4. `outcome == deny_requested` 必须 `strong_audit == false` 且 `enforcement_confirmed == false`（`deny_requested` 只是**请求拒绝**，不等于已成功拦截 `denied`）。
5. `action_kind ∈ {fixed_put, offline_verify_run}` 且 `outcome ∈ {succeeded, denied}` 必须 `tier == broker`；`interactive_hook` 必须 `observed`；`client_report` 必须 `reported`。
6. `outcome ∈ {pending, unknown}` 必须 `resolved_at == null` 且不得声称强审计或已拦截。

违规在离线校验器中以 `weak_evidence_escalation`（弱证据升级）或 `deny_requested_spoof`（请求拒绝冒充已拦截）拒收，**先于**结构码返回，便于消费方区分「越权声称」与「格式错误」。

## 结果状态语义

| outcome | 含义 | 闭合 |
| --- | --- | --- |
| `succeeded` / `failed` / `denied` | 动作已闭合：`denied` 仅表示 broker 已拦截 | `resolved_at` 必填 |
| `deny_requested` | 只发出拒绝请求，**尚未确认拦截** | `resolved_at` 必填 |
| `pending` | 结果未闭合，必须继续等待 | `resolved_at` 必须 null |
| `unknown` | 核对后仍无法确定，禁止猜测 | `resolved_at` 必须 null |

## 串链规则

`decision_receipt_id` 必填，指向同任务 `D`；接收方上下文若带 `decision_receipts` 锚点，未知标识即 `broken_chain`。强控资源动作以 `lease_receipt_id` + `fencing_token` 关联 `L`，未知租约即 `broken_chain`，令牌不高于锚点即 `stale_fencing_token`。E 的 `correlation.parent_receipt_id` / `parent_digest` 负责回执间接链，规则与 `D`、`L` 完全一致。

### 接收方必须实现的时间、关联链与策略引用规则（语义级）

- **时间合法性**：`issued_at`、`expires_at`、`revoked_at`（非 null 时）、`action.resolved_at`（非 null 时）与接收方核验时刻必须是**合法日历** RFC 3339 时刻：格式严格（大写 `T`、无空格、显式 `Z` 或 `±HH:MM` 时区），且真实月/日/时/分/秒并在 `datetime` 可表示范围内。任一非法（如 `2027-13-45T99:99:99Z`、`2027-02-30T11:00:00Z`、`2027-01-15 12:00:00+00:00`、缺时区，或 `0001-01-01T00:00:00+00:01` 这类时区偏移越界极值）→ `schema`，**fail-closed：不崩溃、不当作零值或过期处理**，且不进入任何时间比较。
- **关联链**：上下文提供 `last_sequence` 时它必须是 `>= 0` 的整数（`bool`、浮点、字符串、负数一律 `schema`），且必须 `sequence == last_sequence + 1`（回退**与跳号**均 `out_of_order`）；`parent_receipt_id == receipt_id`（自环）、上下文提供 `last_receipt_id` 时 `parent_receipt_id != last_receipt_id`（分叉挂旧父）均 `broken_chain`。
- `provenance.tier = policy` 时 `policy_ref` 必须非 null（公共 Schema `if/then` 强制），否则 `schema`。

## 离线核验顺序与错误码

接收方按顺序判定，命中即拒收：

| 序 | 判定 | 错误码 |
| --- | --- | --- |
| 1 | `schema_version` / `contract` 不在支持集合 | `unknown_version` |
| 2 | 弱证据升级 / `deny_requested` 冒充已拦截 | `weak_evidence_escalation` / `deny_requested_spoof` |
| 3 | 未声明字段 → `unknown_field`；命中防泄露模式 → `privacy_leak`；其余结构失败（含 `tier=policy` 缺 `policy_ref`） | `schema` |
| 4 | `project_id` / `run_id` / `task_id` 与本轮上下文不一致 | `cross_task` |
| 4a | `issued_at` / `expires_at` / `revoked_at` / `action.resolved_at` / 接收方 `now` 非法日历或格式、或 `context.last_sequence` 非 `>= 0` 整数 | `schema` |
| 5 | `sequence != last_sequence + 1`（回退或跳号）、`expires_at <= issued_at`、`issued_at` 晚于核验时刻 | `out_of_order` |
| 6 | `receipt_id` 或 `action_id` 已消费 | `replay` |
| 7 | 核验时刻 `>= expires_at` | `expired` |
| 8 | `status == revoked` 或 `revoked_at` 非 null | `revoked` |
| 9 | 自环（`parent_receipt_id == receipt_id`）、父引用缺失/摘要不符、上下文带 `last_receipt_id` 时分叉挂旧父、`decision_receipt_id` 或 `lease_receipt_id` 不在锚点 | `broken_chain` |
| 10 | 非 broker 携带 broker 字段，或 broker 锚点缺失/不符 | `broker_spoof` |
| 11 | `fencing_token` 不高于租约锚点 | `stale_fencing_token` |
| 12 | 重算 `digest` 不一致 | `digest_mismatch` |

`digest` 按 E 规则计算：去掉 `digest` 后以 `json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)` 编码 UTF-8 求 SHA-256。

## 兼容与回滚

新增可选字段仍属破坏性变更（对象封闭），须另起 `action-receipt/v2` 与 `agentos.correlation/v2`；`v1` 消费者遇未知版本一律拒收，不得降级猜测。回滚锚点为 [`manifest.json`](manifest.json)：先复算各文件 SHA-256 与清单比对，再整体回退到上一提交；本包与 `D`、`L` 共用 [correlation-v1.schema.json](../../common/correlation-v1.schema.json)，回滚不得单独改动 E。

## 消费方验收步骤

1. 用本包 `manifest.json` 复算摘要，确认样本未被改动。
2. 跑离线校验器：`python3 -B -m unittest discover -s tests`（或只跑 `tests/contracts/action_receipt`）。
3. 逐例核对 `fixtures/index.json`：4 个正例必须 `accept`，全部反例必须命中表内错误码。
4. 接入方须实现上表全部判定（含 4a 时间与 `last_sequence` 合法性），并拒绝任何 `weak_evidence_escalation` / `deny_requested_spoof`；不得把 `observed` / `reported` 当作强审计或已拦截。
5. 记录自身上下文锚点（`parents`、`trusted_brokers`、`decision_receipts`、`lease_receipts`、`seen_receipt_ids`、`seen_action_ids`、`last_sequence`、`last_receipt_id`），再消费真实回执。
