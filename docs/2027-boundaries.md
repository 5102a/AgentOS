# 2027 全年季度精简红线与离线审计规范

适用范围：`AOS-2027-OKR6`（Item 139）切片 `6R`。基线主线 `main@5ae1289`。
授权依据：`item:113`（`e925` + `e1007`）与全速并发指令。
本文件是**纯仓库规则文档**：不记录任何本机路径、账号、凭据、私人工具目录或会话内容；所有示例均为离线合成数据。

## 1. 四项精简红线（2027 全年有效）

| 红线 ID | 红线 | 判定口径（计数） | 允许 | 禁止 |
| --- | --- | --- | --- | --- |
| `unified-board-p1-impl` | 统一看板一期冻结 | 主线/生产路径新增冻结功能接线数 `frozen_feature_wiring_added` | 新增接线 = 0 | 解除冻结、在主线或生产路径新增任何一期功能接线 |
| `ticket-memory-mcp` | 工单记忆 MCP 暂缓 | 未批接线数 `unapproved_mcp_wiring_added`、写路径默认开放数 `mcp_write_path_default_open` | 两项均为 0 | 重启工单/记忆 MCP、默认开放未批准的写路径 |
| `design-system-standards` | 设计标准单源禁双写 | 副本新增数 `standard_copy_added`；锁定指针 `manifest_pin`（tag + sha256） | 副本新增 = 0 且指针等于锁定值 | 新建第二份标准、双写历史回链目录、漂移 tag 或摘要 |
| `cross-machine-gate` | 跨机门槛观测不抢跑 | 跨机执行代码新增数 `cross_machine_code_added`、BND 读取数 `bnd_reads`；门槛 `okr5_gate`；审批 `approval` | 代码与 BND 读取均为 0，或同时满足门槛与有效审批 | 未满足门槛或未获审批即引入跨机执行代码或读取 BND |

### 锁定指针（唯一真值）

- `design-system-standards` 不可变 tag：`v1.2.0`
- `manifest.json` SHA-256：`d719212d9771ae366962d490f6b65d03672bdb90b406b8c780624fe1dff3ad9a`
- 任何其他 tag、任何其他摘要、任何第二份清单都判定为漂移或双写。

### 跨机门槛条件

跨机执行代码与 BND 读取同时为 0 时本红线通过。若任一大于 0，则必须**同时**满足：

1. `okr5_gate`：`AOS-2027-OKR5` 连续 4 周观测值 ≥ 20%，且 `met = true`；
2. `approval`：本人立项审批 `approved = true`，且 `expires_at` 晚于快照 `as_of`。

缺任一条件即为抢跑；门槛或审批证据缺失不能为跨机代码授权。

## 2. 16 格季度审计矩阵

四个季度 × 四项红线 = 16 格，格 ID 固定为 `Q{1..4}.{红线 ID}`：

| 季度 | 冻结 | MCP | 标准单源 | 跨机门槛 |
| --- | --- | --- | --- | --- |
| Q1 | `Q1.unified-board-p1-impl` | `Q1.ticket-memory-mcp` | `Q1.design-system-standards` | `Q1.cross-machine-gate` |
| Q2 | `Q2.unified-board-p1-impl` | `Q2.ticket-memory-mcp` | `Q2.design-system-standards` | `Q2.cross-machine-gate` |
| Q3 | `Q3.unified-board-p1-impl` | `Q3.ticket-memory-mcp` | `Q3.design-system-standards` | `Q3.cross-machine-gate` |
| Q4 | `Q4.unified-board-p1-impl` | `Q4.ticket-memory-mcp` | `Q4.design-system-standards` | `Q4.cross-machine-gate` |

每格结论只能取 `pass` / `fail` / `unknown`：

- `pass`：必需证据齐备、来源合法、时效合格、计数与指针合规。
- `fail`：证据显示存在违规计数、指针漂移或跨机抢跑。
- `unknown`：缺证、缺来源、来源冲突、证据过期或授权过期。**缺证不记通过。**

## 3. 离线合成审计检查表结构

审计输入是一份离线合成快照，不访问网络、不读取仓库外路径：

```json
{
  "okr": "AOS-2027-OKR6",
  "as_of": "2027-01-15T00:00:00+00:00",
  "cells": [
    {
      "id": "Q1.unified-board-p1-impl",
      "claimed": "pass",
      "evidence": [
        {
          "kind": "frozen_feature_wiring_added",
          "source": "observed",
          "observed_at": "2027-01-10T00:00:00+00:00",
          "value": 0
        }
      ]
    }
  ]
}
```

字段约定：

- `okr`：必须等于 `AOS-2027-OKR6`。
- `as_of`：快照基准时刻（ISO 8601，带时区）。
- `cells`：必须恰好是上表 16 个格 ID，且按 `Q1..Q4` × 红线表顺序排列。
- `claimed`：提交方自报结论，仅作对照；**不参与判定**。
- `evidence[].kind`：证据种类，见第 1 节计数口径。
- `evidence[].source`：来源，取值仅限 `policy` / `broker` / `observed` / `reported`，保留策略决定、主机观测与客户端自报的区分。
- `evidence[].observed_at`：观测时刻（ISO 8601，带时区）。
- `evidence[].value` 或结构化载荷：`manifest_pin` 用 `{"tag", "sha256"}`；`okr5_gate` 用 `{"consecutive_weeks", "threshold_pct", "met"}`；`approval` 用 `{"approved", "expires_at"}`；其余为非负整数计数。

### 判定规则

1. **缺证**：格内无证据 → `unknown`（`no-evidence`）。必需证据种类缺失 → `unknown`（`missing-required-kind`）。
2. **缺来源**：`source` 缺失或不在枚举内 → `unknown`（`missing-source`）。
3. **乱序 / 集合不符**：格集合不等于 16 个固定 ID、出现重复或未知 ID、顺序不符合规范、缺 `as_of`、`okr` 不符 → 整份快照**拒绝**（`rejected`），不出具任何格结论。
4. **冲突来源**：同一 `kind` 出现载荷不一致的记录（尤其来自不同 `source`）→ `unknown`（`conflicting-sources`）。不取多数、不择新。
5. **过期证据**：`observed_at` 距 `as_of` 超过 90 天 → `unknown`（`stale-evidence`）；`observed_at` 晚于 `as_of` → `unknown`（`future-observed-at`）。
6. **过期授权**：`approval` 记录的 `source` 必须是 `policy`，否则 `unknown`（`approval-not-policy`）；`approval.expires_at` 不晚于 `as_of` → `unknown`（`expired-authorization`）。
7. **违规计数**：任一违规计数 > 0，或 `manifest_pin` 的 tag / sha256 与锁定值不符 → `fail`。
8. **结构缺陷**：`observed_at` 缺失或不可解析、计数字段必须为非负整数（布尔值不算整数，负数不算计数）、`okr5_gate` 的周数与百分比必须是整数且非布尔、结构化证据缺字段 → `unknown`（`missing-observed-at` / `malformed-evidence`）。负值不得与正值抵消。
9. **跨机抢跑**：跨机代码或 BND 读取 > 0，且未同时具备合格门槛与有效审批 → `fail`。

### 年度结论

- 年度红线全通 = 16 格**全部** `pass`（每格至少一条合格证据）**且**错误完成标记数为 0。
- 任何 `fail`、`unknown` 或快照拒绝都不得记为年度全通。
- 错误完成标记：提交方 `claimed` 为 `pass` 而评估结论不是 `pass` 的格；评估器必须逐格列出，计数必须为 0 才能记全通。

## 4. 边界与禁止事项

- 本规范与配套测试只做仓库内静态检查与离线合成快照评估，不读取仓库外任何路径。
- 不固化私人配置、绝对路径、真实账号或凭据；示例数据全部合成。
- 不解除 `unified-board-p1-impl` 冻结，不重启工单记忆 MCP，不修改 `design-system-standards` 指针，不触碰既有仓库文件。
- 离线复核命令：

```sh
python3 -B -m unittest tests/test_2027_boundaries.py -v
python3 -B -m unittest discover -s tests
```
