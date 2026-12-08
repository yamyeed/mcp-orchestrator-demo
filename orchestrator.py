"""最小 Harness 编排器。

做的事，按层级分：
  L1 输入    —— 用户给一个订单号 + SKU + 数量
  L2 理解    —— 拆成两个子任务（查订单 / 查库存），各自交给一个子 agent
  L3 判断    —— 子 agent 只返回事实；是否放行由 policy server 的确定性规则判
  L4 边界    —— 证据不足或超线 → 进审批队列（落盘），不自动放行
  L5 输出    —— 结论 + 为什么 + 审计事件
  L6 观测    —— 每次工具调用一条审计事件，写 JSONL

刻意不做的事：
  - 不做自然语言路由（那是模型的事，这里用固定 plan，便于复现）
  - 不允许子 agent 自己改规则
  - 审批队列落盘，进程重启后能续
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parent
SERVER_DIR = ROOT / "servers"
EVIDENCE_DIR = ROOT / "evidence"
APPROVAL_QUEUE = EVIDENCE_DIR / "approval_queue.jsonl"
AUDIT_LOG = EVIDENCE_DIR / "audit.jsonl"

PY = sys.executable


def _params(script: str) -> StdioServerParameters:
    return StdioServerParameters(command=PY, args=[str(SERVER_DIR / script)], cwd=str(ROOT))


@dataclass
class Audit:
    """L6 观测：所有工具调用落一条，失败也落。"""

    path: Path = AUDIT_LOG
    run_id: str = ""
    events: list = field(default_factory=list)

    def record(self, **kw):
        ev = {"ts": round(time.time(), 3), "run_id": self.run_id, **kw}
        self.events.append(ev)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")

    def summary(self) -> dict:
        return {
            "total_calls": len(self.events),
            "failed_calls": sum(1 for e in self.events if not e.get("ok")),
            "by_agent": {
                a: sum(1 for e in self.events if e.get("agent") == a)
                for a in {e.get("agent") for e in self.events}
            },
        }


class SubAgent:
    """一个子 agent = 一个 MCP 连接 + 一份白名单。

    白名单是关键：子 agent 只能调自己那摊工具，不能越界。
    """

    def __init__(self, name: str, params: StdioServerParameters,
                 allowed: set[str], audit: Audit, stack: AsyncExitStack):
        self.name = name
        self.params = params
        self.allowed = allowed
        self.audit = audit
        self._stack = stack
        self.session: ClientSession | None = None

    async def __aenter__(self):
        read, write = await self._stack.enter_async_context(stdio_client(self.params))
        self.session = await self._stack.enter_async_context(ClientSession(read, write))
        await self.session.initialize()
        return self

    async def call(self, tool: str, args: dict) -> dict:
        if tool not in self.allowed:
            # 越界在本地就拦掉，不发给 server —— 和问数项目的「解析层拒绝」同构
            self.audit.record(agent=self.name, tool=tool, ok=False,
                              error="TOOL_NOT_ALLOWED", args=args)
            return {"ok": False, "error": "TOOL_NOT_ALLOWED",
                    "message": f"{self.name} 无权调用 {tool}"}

        t0 = time.perf_counter()
        try:
            res = await self.session.call_tool(tool, args)
            payload = _extract(res)
            ok = bool(payload.get("ok", True)) if isinstance(payload, dict) else True
            self.audit.record(agent=self.name, tool=tool, ok=ok, args=args,
                              ms=round((time.perf_counter() - t0) * 1000, 1),
                              result=payload if not ok else _brief(payload))
            return payload
        except Exception as exc:                       # noqa: BLE001
            self.audit.record(agent=self.name, tool=tool, ok=False, args=args,
                              error=f"{type(exc).__name__}: {exc}",
                              ms=round((time.perf_counter() - t0) * 1000, 1))
            return {"ok": False, "error": "TOOL_EXCEPTION", "message": str(exc)}


def _extract(res) -> dict:
    """把 CallToolResult 转成 dict。工具返回的是 JSON，取第一个 text block。"""
    for block in getattr(res, "content", []) or []:
        text = getattr(block, "text", None)
        if text:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"ok": True, "raw": text}
    return {"ok": False, "error": "EMPTY_RESULT"}


def _brief(payload: dict) -> dict:
    """审计里不落全量数据，只落能复核的摘要。"""
    if not isinstance(payload, dict):
        return {"raw": str(payload)[:120]}
    keys = [k for k in ("count", "ok") if k in payload]
    return {k: payload[k] for k in keys} or {"keys": list(payload)[:5]}


@dataclass
class RunResult:
    order_id: str
    sku: str
    qty: int
    facts: dict = field(default_factory=dict)
    decision: str = ""
    reasons: list = field(default_factory=list)
    pending_approval_id: str | None = None
    errors: list = field(default_factory=list)


class Orchestrator:
    def __init__(self, order_id: str, sku: str, qty: int):
        self.order_id = order_id
        self.sku = sku
        self.qty = qty
        self.audit = Audit(run_id=f"{order_id}-{int(time.time())}")

    async def run(self, approve_id: str | None = None,
                  approved_row: dict | None = None) -> RunResult:
        result = RunResult(self.order_id, self.sku, self.qty)

        # 如果是「批准后续跑」，用调用方已取到的队列行，避免二次落盘
        approved = approved_row
        if approve_id and approved is None:
            approved = _take_approval(approve_id)
            if approved is None:
                result.errors.append(f"审批单 {approve_id} 不存在或已处理")
                result.decision = "reject"
                result.reasons = ["审批单无效"]
                return result

        async with AsyncExitStack() as stack:
            orders = await SubAgent("orders", _params("northwind_server.py"),
                                    {"list_orders", "get_order"}, self.audit, stack).__aenter__()
            inv = await SubAgent("inventory", _params("inventory_server.py"),
                                 {"check_stock", "list_low_stock"}, self.audit, stack).__aenter__()
            policy = await SubAgent("policy", _params("policy_server.py"),
                                    {"check_shipment_policy"}, self.audit, stack).__aenter__()

            # L2：两个子 agent 并行取事实，互不依赖
            order_task = orders.call("get_order", {"order_id": self.order_id})
            stock_task = inv.call("check_stock", {"sku": self.sku, "qty": self.qty})
            order_res, stock_res = await asyncio.gather(order_task, stock_task)

            # 子 agent 失败：不隐瞒，记进 errors，继续用能拿到的部分
            if not order_res.get("ok"):
                result.errors.append(f"orders: {order_res.get('message')}")
            if not stock_res.get("ok"):
                result.errors.append(f"inventory: {stock_res.get('message')}")

            result.facts = {
                "order": order_res.get("order"),
                "stock": stock_res.get("stock"),
                "errors": result.errors,
            }

            # L3：判断交给确定性规则，模型不参与。
            # 把子 agent 的失败码一起传下去，让规则层能区分「不存在」与「判不了」。
            pol_args = {"order": order_res.get("order") or {},
                        "stock": stock_res.get("stock") or {},
                        "error_codes": _error_codes(order_res, stock_res, result.errors)}
            pol = await policy.call("check_shipment_policy", pol_args)
            result.decision = pol.get("decision", "needs_human")
            result.reasons = list(pol.get("reasons") or [])

        # L4：要人确认的，进队列落盘；已批准的直接过
        if result.decision == "needs_human":
            if approved and approved.get("payload") == _payload(result):
                result.decision = "approve"
                result.reasons.append(f"人工批准（{approve_id}）：{approved.get('note', '')}")
                self.audit.record(agent="human", tool="approve", ok=True,
                                  approval_id=approve_id, args={"note": approved.get("note")})
            else:
                aid = _push_approval(result)
                result.pending_approval_id = aid
                self.audit.record(agent="system", tool="enqueue_approval", ok=True,
                                  approval_id=aid, reason=result.reasons)

        return result


def _payload(r: RunResult) -> dict:
    return {"order_id": r.order_id, "sku": r.sku, "qty": r.qty}


def _error_codes(order_res: dict, stock_res: dict, errors: list[str]) -> list[str]:
    """把子 agent 的失败转成规则层能读的码：NOT_FOUND / UPSTREAM_ERROR / TOOL_EXCEPTION。"""
    codes = []
    for name, res in (("orders", order_res), ("inventory", stock_res)):
        if not res.get("ok"):
            kind = res.get("error") or "UPSTREAM_ERROR"
            codes.append(f"{kind}:{name}")
    if errors and not codes:
        codes.append("UPSTREAM_ERROR:orchestrator")
    return codes


def _push_approval(r: RunResult) -> str:
    aid = f"AP-{int(time.time() * 1000)}"
    APPROVAL_QUEUE.parent.mkdir(parents=True, exist_ok=True)
    with APPROVAL_QUEUE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "approval_id": aid, "status": "pending",
            "payload": _payload(r), "decision": r.decision,
            "reasons": r.reasons, "facts": r.facts,
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }, ensure_ascii=False) + "\n")
    return aid


def _pending() -> list[dict]:
    if not APPROVAL_QUEUE.exists():
        return []
    rows = [json.loads(x) for x in APPROVAL_QUEUE.read_text(encoding="utf-8").splitlines() if x.strip()]
    return [r for r in rows if r.get("status") == "pending"]


def _mark(aid: str, status: str, note: str = "") -> None:
    if not APPROVAL_QUEUE.exists():
        return
    rows = [json.loads(x) for x in APPROVAL_QUEUE.read_text(encoding="utf-8").splitlines() if x.strip()]
    for r in rows:
        if r["approval_id"] == aid:
            r["status"] = status
            r["note"] = note
            r["resolved"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    APPROVAL_QUEUE.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def _take_approval(aid: str) -> dict | None:
    """从队列取出**仍为 pending** 的单。已 resolved 的一律不返回。"""
    for r in _pending():
        if r["approval_id"] == aid:
            return r
    return None


# ------------------------------------------------------------------ CLI

async def _main(argv: list[str]) -> int:
    # --json：只吐一行机器可读结果（结果 + 审计摘要），给脚本和测试用
    as_json = "--json" in argv
    argv = [a for a in argv if a != "--json"]

    cmd = argv[1] if len(argv) > 1 else "run"

    if cmd == "run":
        order_id = argv[2] if len(argv) > 2 else "SO-1003"
        sku = argv[3] if len(argv) > 3 else "SKU-A100"
        qty = int(argv[4]) if len(argv) > 4 else 50
        orch = Orchestrator(order_id, sku, qty)
        r = await orch.run()
        _print(r, orch.audit, as_json)
        return 0

    if cmd == "pending":
        rows = _pending()
        data = [{k: r[k] for k in ("approval_id", "payload", "reasons")} for r in rows]
        print(json.dumps(data, ensure_ascii=False, indent=None if as_json else 2))
        return 0

    if cmd == "approve":
        aid = argv[2]
        note = argv[3] if len(argv) > 3 else "主管确认放行"
        row = _take_approval(aid)
        if not row:
            print(f"审批单 {aid} 不存在或已处理"); return 1
        orch = Orchestrator(row["payload"]["order_id"], row["payload"]["sku"], row["payload"]["qty"])
        r = await orch.run(approve_id=aid, approved_row=row)
        _mark(aid, "approved", note)
        _print(r, orch.audit, as_json)
        return 0

    if cmd == "reject":
        aid = argv[2]
        _mark(aid, "rejected", argv[3] if len(argv) > 3 else "人工拒绝")
        print(f"{aid} 已标为 rejected")
        return 0

    print(__doc__)
    return 2


def _print(r: RunResult, audit: Audit | None = None, as_json: bool = False) -> None:
    payload = {
        "order_id": r.order_id, "sku": r.sku, "qty": r.qty,
        "decision": r.decision, "reasons": r.reasons,
        "pending_approval_id": r.pending_approval_id,
        "errors": r.errors,
        "facts": r.facts,
    }
    if audit is not None:
        payload["audit"] = audit.summary()
    print(json.dumps(payload, ensure_ascii=False,
                     separators=(",", ":") if as_json else None,
                     indent=None if as_json else 2))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main(sys.argv)))
