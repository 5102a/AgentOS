# decision-receipt/v1

**用途**　一张可离线核验的决策回执：把「推荐」「准入」「执行许可」三件事分开记录，并用公共关联字段 [E](../../common/correlation-v1.md) 串联同一任务的建议、本机资源租约（`resource-lease/v1`）与动作结果（`action-receipt/v1`）。

**边界**　本契约只描述**已作出的裁定**，不启动客户端、不派发、不写反馈、不含命令参数串。`execution_allowed=true` 只是「本次裁定允许执行」，仍不等于已执行；执行结果只能由 `action-receipt/v1` 记录。

## 文件

| 文件 | 作用 |
| --- | --- |
| `decision-receipt.v1.schema.json` | Draft 2020-12 封闭对象 Schema（`additionalProperties: false`） |
| `manifest.json` | 本包核心文件与全部样本的 SHA-256 摘要，离线可复算 |
| `fixtures/index.json` | 样本索引：核验上下文 + 每例的预期结果码 |
| `fixtures/positive-*.json` | 合法正例（准入通过、明确拒绝、接链） |
| `fixtures/negative-*.json` | 对抗反例（串接、错序、重放、过期、撤销、未知版本、断链、冒充 broker、越权字段、泄露、执行越权、摘要不符） |

## 顶层字段

E 的十个字段（`schema_version`、`contract`、`receipt_id`、`correlation`、`issued_at`、`expires_at`、`status`、`revoked_at`、`provenance`、`digest`）按 [correlation-v1.md](../../common/correlation-v1.md) 原样平铺在顶层，语义不得改写；本包把 `contract` 固定为 `decision-receipt/v1`。第 11 个字段是 `decision`。

### `decision`（封闭对象）

| 字段 | 类型 | 语义 |
| --- | --- | --- |
| `recommendation.status` | `recommended` \| `conditional` \| `alternative_only` \| `incompatible` \| `hold` | **推荐**：只表示「选型建议」，不构成放行 |
| `recommendation.basis` | `screened` \| `packet` \| `conditional` \| `alternative` \| `none` | 建议依据 |
| `admission.status` | `admitted` \| `rejected` \| `wait` | **准入**：本轮是否具备席位与前置条件 |
| `admission.shortfall` | 0–8 | 准入缺口席数 |
| `execution_allowed` | boolean | **执行许可**：显式布尔。推荐为 `recommended` 不等于放行 |
| `execution_blockers` | `safe_text[]`（去重） | 阻断原文或固定码；非空即不得放行 |
| `binding` | null \| 对象 | 放行时的精确绑定；未放行必须为 `null` |
| `refusal_reasons` | `{code, detail}[]` | 拒绝/等待原因；`code` 取固定枚举，`detail` 为 `safe_text` 或 `null` |

`binding`（封闭对象，全部必填）：`client`（`codex` \| `agy`）、`model`、`effort`、`pool`、`vendor`、`no_extra_charge`（固定 `true`）、`wallet`（固定 `false`）。绑定必须精确成对：`codex` 只配 `gpt-6.3-astra` / `pool=codex` / `vendor=openai`；`agy` 只配 `gemini-4-neon` 或 `gemini-helium` / `pool=agy` / `vendor=google` 且强度限 `medium`/`high`/`xhigh`。池归属等于客户端，禁止钱包、额外点数与付费回退。

### 结构级门禁（Schema 内 `if/then`）

- `execution_allowed=true` ⇒ `admission.status=admitted` 且 `shortfall=0`、`execution_blockers` 为空、`binding` 非 null、`refusal_reasons` 为空。
- `admission.status` 为 `rejected` 或 `wait` ⇒ `execution_allowed=false`、`binding=null`、`refusal_reasons` 至少一条。
- `recommendation.status` **不参与**放行门禁：推荐再强也不能单独放行。接收方须额外核对 `execution_allowed=true` 时 `recommendation.status=recommended`，否则拒收（`execution_not_permitted`）。

## 错误码

接收方按 [correlation-v1.md](../../common/correlation-v1.md) 的顺序核验，命中即拒收：

| 码 | 触发 |
| --- | --- |
| `unknown_version` | `schema_version` / `contract` 不在支持集合 |
| `unknown_field` | 出现未声明字段（封闭对象被破坏） |
| `privacy_leak` | 命中防泄露模式（绝对路径、密钥类词、凭据前缀） |
| `schema` | 其他 Draft 2020-12 结构或跨字段门禁失败；`issued_at` / `expires_at` / `revoked_at` / 接收方 `now` 不是合法日历 RFC 3339 时刻（含缺时区）时也归此码，**fail-closed，不崩溃** |
| `cross_task` | `project_id` / `run_id` / `task_id` 与本轮可信上下文不一致 |
| `out_of_order` | 上下文提供 `last_sequence` 时 `sequence != last_sequence + 1`（回退或跳号）、`expires_at <= issued_at`、`issued_at` 晚于核验时刻 |
| `replay` | `receipt_id` 已消费过 |
| `expired` | 核验时刻 `>= expires_at` |
| `revoked` | `status=revoked` 或 `revoked_at` 非 null |
| `broken_chain` | 自环（`parent_receipt_id == receipt_id`）、缺父引用、父摘要不符、父回执未知，或上下文提供 `last_receipt_id` 时挂载了旧父回执（分叉） |
| `broker_spoof` | 非 `broker` 层携带 broker 身份，或 `broker` 层身份/摘要不在可信锚点 |
| `execution_not_permitted` | 未获推荐却放行 |
| `digest_mismatch` | 重算 `digest` 不一致 |

## `digest` 算法

去掉 `digest` 字段后，对其余对象做 `json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)`，UTF-8 编码求 SHA-256，写作 `sha256:<64 hex>`。核验方必须重算，不得信任回执自报。

## 兼容与演进

- **非破坏性**：无。对象封闭，新增字段即破坏性变更。
- **破坏性变更**：另起大版本（`decision-receipt/v2` 与 `agentos.correlation/v2`），与 v1 并存；不得原地改字段名、语义、枚举或门禁。
- **未知版本**：一律拒收（`unknown_version`），禁止降级猜测或忽略版本字段。
- **回滚指针**：`manifest.json` 是回滚锚点。消费者升级前记录当前 `manifest.json` 的摘要；出现拒收异常时回退到上一版摘要对应的包并重跑离线测试，不得就地修改样本或摘要。

## 消费者验收步骤

1. 复算 `manifest.json` 全部摘要，不一致即停用本包。
2. 用 Draft 2020-12 校验器加载 `decision-receipt.v1.schema.json`（外部 `$ref` 指向 `../../common/correlation-v1.schema.json` 的 `$id`），跑 `fixtures/index.json` 全部样本：正例全过，反例按 `expect` 拒收。
3. 接入方按上表顺序实现语义核验，并提供本轮可信上下文（`project_id` / `run_id` / `task_id`、核验时刻、已消费 `receipt_id`、父回执摘要表、可信 broker 锚点）。
4. 只展示 `decision` 与关联键；不得把回执当作执行凭证，不得据 `execution_allowed` 推断已执行。
5. 保留拒收码与 `receipt_id` 以便复核；不得把原始回执正文外发给无关项目。

## 离线测试

仓库根目录：`python3 -B -m unittest discover -s tests`。校验器与测试为纯标准库；装有 `jsonschema` 的环境会额外做 Draft 2020-12 元 Schema 校验与样本交叉核对，并回归 `tests/check_orca_schema.py`。
