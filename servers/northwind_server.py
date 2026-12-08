"""Northwind MCP server —— 订单查询（只读）。

演示用最小实现：
  - list_orders(status?, limit?)
  - get_order(order_id)
  - 故意不提供任何写入 tool。

所有数据是内存里的假数据，不连任何真实数据库。
"""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

mcp = MCPServer(
    name="northwind-orders",
    title="Northwind Orders (read-only)",
    version="0.1.0",
)

# order_id -> 订单
_ORDERS: dict[str, dict] = {
    "SO-1001": {"id": "SO-1001", "customer": "Acme Ltd", "status": "shipped",
                "amount_cny": 128000, "items": 4, "created": "2026-11-03"},
    "SO-1002": {"id": "SO-1002", "customer": "Beta GmbH", "status": "pending",
                "amount_cny": 46000, "items": 2, "created": "2026-11-19"},
    "SO-1003": {"id": "SO-1003", "customer": "Gamma KK", "status": "shipped",
                "amount_cny": 231500, "items": 9, "created": "2026-10-28"},
    "SO-1004": {"id": "SO-1004", "customer": "Acme Ltd", "status": "cancelled",
                "amount_cny": 9800, "items": 1, "created": "2026-11-26"},
    "SO-1005": {"id": "SO-1005", "customer": "Delta SA", "status": "pending",
                "amount_cny": 73500, "items": 3, "created": "2026-12-01"},
}

_ALLOWED_STATUS = {"pending", "shipped", "cancelled"}


@mcp.tool()
def list_orders(status: str = "", limit: int = 20) -> dict:
    """列出订单。status 可留空；取值 pending / shipped / cancelled。limit 默认 20，上限 50。"""
    if limit < 1 or limit > 50:
        # 显式拒绝而不是悄悄截断：调用方要能知道自己被限流了
        return {"ok": False, "error": "ARG_INVALID",
                "message": f"limit 必须在 1..50，收到 {limit}"}

    status = (status or "").strip().lower()
    if status and status not in _ALLOWED_STATUS:
        return {"ok": False, "error": "ARG_INVALID",
                "message": f"status 只接受 {sorted(_ALLOWED_STATUS)} 或空，收到 {status!r}"}

    rows = [o for o in _ORDERS.values() if not status or o["status"] == status]
    rows.sort(key=lambda o: o["created"], reverse=True)
    return {"ok": True, "count": len(rows), "orders": rows[:limit]}


@mcp.tool()
def get_order(order_id: str) -> dict:
    """按订单号取单张订单。order_id 例：SO-1001。"""
    key = (order_id or "").strip().upper()
    if not key:
        return {"ok": False, "error": "ARG_INVALID", "message": "order_id 不能为空"}
    order = _ORDERS.get(key)
    if order is None:
        # 统一返回 ok=false，不抛异常：让编排器能把它当成「一次可重试/可上报的失败」
        return {"ok": False, "error": "NOT_FOUND", "message": f"没有订单 {key}"}
    return {"ok": True, "order": order}


if __name__ == "__main__":
    mcp.run("stdio")
