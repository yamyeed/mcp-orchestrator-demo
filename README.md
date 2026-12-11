# MCP Orchestrator Demo

[![CI](https://github.com/yamyeed/mcp-orchestrator-demo/actions/workflows/ci.yml/badge.svg)](https://github.com/yamyeed/mcp-orchestrator-demo/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

一个最小但可运行的多智能体 Harness：**3 个 MCP server + 1 个编排器 + 12 项不变量测试**。

做这个东西是为了回答一个问题：**Agent 平台里，哪些判断该交给模型，哪些必须交给确定性代码。**

答案是：**模型负责取事实和解释，放行权归规则层。** 这不是设计洁癖，是因为放行错了没人能说清哪一步放的行。

---

## 它长什么样

```
                 ┌──────────────────────────────┐
   输入 ────────▶│  Orchestrator                │
   order+sku+qty │  L2 拆两个子任务（并行）      │
                 └───────┬──────────┬───────────┘
                         │          │
              ┌──────────▼──┐  ┌────▼──────────┐
              │ orders      │  │ inventory     │   ← 各自一个 MCP 连接
              │ (MCP, 只读) │  │ (MCP, 只读)   │      各自一份工具白名单
              └──────────┬──┘  └────┬──────────┘
                         └────┬─────┘
                              ▼
                    ┌───────────────────┐
                    │ policy (MCP)      │  ← 纯确定性规则，不调模型
                    │ approve/human/reject
                    └─────────┬─────────┘
                              ▼
              ┌───────────────┴───────────────┐
              │ approve      → 直接放行       │
              │ needs_human  → 落盘审批队列    │
              │ reject       → 记原因，不放行  │
              └───────────────────────────────┘
```

## 文件

| 文件 | 作用 |
|---|---|
| `servers/northwind_server.py` | MCP server：订单查询（`list_orders` / `get_order`） |
| `servers/inventory_server.py` | MCP server：库存查询（`check_stock` / `list_low_stock`） |
| `servers/policy_server.py` | MCP server：发货规则（`check_shipment_policy`），纯确定性 |
| `orchestrator.py` | 编排器：并发调子 agent、白名单、审批队列、审计 |
| `tests/test_orchestrator.py` | 12 项不变量测试 |
| `evidence/` | 每条判定路径的实际输出存档 |

依赖：`mcp` 2.3.0（SDK 2.x，`FastMCP` 已改名 `MCPServer`）。

## 跑起来

```bash
# 一次性
python3 -m venv .venv && ./.venv/bin/pip install mcp pytest

# 单次运行
./.venv/bin/python orchestrator.py run SO-1003 SKU-A100 50

# 机器可读（测试用）
./.venv/bin/python orchestrator.py run SO-1003 SKU-A100 50 --json

# 审批闭环
./.venv/bin/python orchestrator.py pending
./.venv/bin/python orchestrator.py approve AP-xxxx "主管确认"
./.venv/bin/python orchestrator.py reject  AP-xxxx "金额存疑"

# 测试
./.venv/bin/python -m pytest tests/ -q
```

## 判定分级：三档，不是二值

这是整个 demo 的核心，也是我在费用审核 POC 里踩出来的：

| 档 | 触发条件 | 动作 | 为什么 |
|---|---|---|---|
| **approve** | 金额 ≤ 免审线 且 库存充足 | 直接放行 | 确定合格，不该消耗人 |
| **needs_human** | 超线 / 缺字段 / 上游异常 | 落盘审批队列，可续跑 | **判不了 ≠ 不合格**，不猜 |
| **reject** | 订单已取消 / 库存不足 / **对象不存在** | 记原因，不放行 | 确定不合格，不该进人工队列 |

**最容易写错的是第三档里的「对象不存在」。** 我第一版把「订单查不到」写成了 `needs_human`，跑出来就是：一个不存在的订单号也会生成一条人工待办。人工队列被噪音淹没之后，这个系统就没有价值了 —— 因为需要人看的那几条被淹在里面。

判定分级的顺序是：**先判确定不合格，再判判不了，最后才是合格。** 反过来写就会出这个 bug。

## 五条设计约束（每条都有测试锁住）

1. **越权在本地拦，不发请求** —— 子 agent 只能调白名单里的工具，`TOOL_NOT_ALLOWED` 直接返回（`test_subagent_cannot_call_outside_whitelist`）
2. **失败必须留痕** —— 任何一次调用，成功失败都写审计，包括越权尝试（`test_failed_calls_are_audited`）
3. **审批可续跑** —— 队列落盘 JSONL，进程重启后按 approval_id 批准并继续，不用重跑整个链路（`test_approval_resumes_and_approves`）
4. **同一单不能重复放行** —— 已 resolved 的审批单再批一次会被拒（同上测试）
5. **子 agent 失败不隐瞒** —— 一个子 agent 挂了，另一个的事实照用，失败进 `errors` 和审计（`test_unknown_sku_rejected_not_queued`）

## 实测结果

| 输入 | 判定 | 原因 |
|---|---|---|
| SO-1002 / SKU-A100 / 10（¥46,000，库存足） | `approve` | 在免审线内 |
| SO-1003 / SKU-A100 / 50（¥231,500，库存足） | `needs_human` → 批准后 `approve` | 超免审线 |
| SO-1002 / SKU-A100 / 500 | `reject` | 需 500，在库 320，缺 180 |
| SO-9999 / SKU-A100 / 10 | `reject` | 订单不存在 |
| SO-1001 / SKU-ZZZ / 10 | `reject` | SKU 不存在 |
| SO-1004 / SKU-C900 / 1 | `reject` | 订单已取消 |
| SO-1005 / SKU-B050 / 5 | `reject` | 在库 0 |

审计摘要示例：`{"total_calls": 4, "failed_calls": 0, "by_agent": {"orders": 1, "inventory": 1, "policy": 1, "human": 1}}`

## 接进 Claude Code（已验证）

```bash
claude mcp add --scope local northwind -- ./.venv/bin/python servers/northwind_server.py
claude mcp add --scope local inventory -- ./.venv/bin/python servers/inventory_server.py
claude mcp add --scope local shipping-policy -- ./.venv/bin/python servers/policy_server.py
claude mcp list          # 三个都 ✔ Connected

claude -p "查订单 SO-1003 和 SKU-A100 库存 50，判断能不能发货" \
  --allowedTools "mcp__northwind__*,mcp__inventory__*,mcp__shipping-policy__*"
```

模型实际返回：`needs_human`，依据是「金额 ¥231,500 超过免审线 ¥100,000」。**模型没有自己拍板放行，因为规则工具没给它这个选项。**

## 已知边界（不要夸大）

- **不接任何真实系统**：三个 server 的数据都是内存里的假数据，没有数据库、没有企业 ERP。
- **没有用 LLM 做路由**：plan 是写死的两个并行子任务。这是刻意的——评审要可复现，路由换成模型就不稳定了。
- **没有做上下文/记忆管理**：有记忆的 Harness 是另一个量级，这个 demo 不覆盖。
- **没有做多轮编排**：子 agent 之间不通信，只有编排器统一汇总。
- **policy 规则是玩具级**：两条金额线 + 库存判断，不是真实财务制度。
- **只有在本地验证过**：单机、单进程，没有并发压力测试。

## 更新记录

- **2026-12-07** 建立。3 个 MCP server + 编排器 + 12 项测试全过；已在 Claude Code 注册并实际驱动调用。
  第一处真 bug：审批流程先标 approved 再取单据，导致批准时查不到；已改为调用方先取行、跑完再落状态。
  第二处语义 bug：「订单不存在」误归 needs_human，会把噪音灌进人工队列；已改为 reject + 分级顺序前置。

## License

[MIT](LICENSE)
