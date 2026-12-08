"""Inventory MCP server —— 库存查询（只读）。

演示用：
  - check_stock(sku, qty?)  —— 查某 SKU 在库数量，可选判断是否够
  - list_low_stock(threshold?) —— 列出低于安全库存的 SKU

故意让 check_stock 在 SKU 不存在时返回 ok=false，
让编排器有机会演示「一个子 agent 失败、整体怎么收」。
"""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

mcp = MCPServer(
    name="inventory",
    title="Inventory (read-only)",
    version="0.1.0",
)

# sku -> {on_hand, safety_stock, warehouse}
_STOCK: dict[str, dict] = {
    "SKU-A100": {"sku": "SKU-A100", "on_hand": 320, "safety_stock": 100, "warehouse": "SZ-01"},
    "SKU-A200": {"sku": "SKU-A200", "on_hand": 42, "safety_stock": 150, "warehouse": "SZ-01"},
    "SKU-B050": {"sku": "SKU-B050", "on_hand": 0, "safety_stock": 60, "warehouse": "DG-02"},
    "SKU-C900": {"sku": "SKU-C900", "on_hand": 880, "safety_stock": 200, "warehouse": "DG-02"},
}


@mcp.tool()
def check_stock(sku: str, qty: int = 0) -> dict:
    """查 SKU 在库数量。传 qty>0 时同时判断是否够发。qty 必须 >= 0。"""
    key = (sku or "").strip().upper()
    if not key:
        return {"ok": False, "error": "ARG_INVALID", "message": "sku 不能为空"}
    if qty < 0:
        return {"ok": False, "error": "ARG_INVALID", "message": f"qty 必须 >= 0，收到 {qty}"}

    row = _STOCK.get(key)
    if row is None:
        return {"ok": False, "error": "NOT_FOUND", "message": f"没有 SKU {key}"}

    result = dict(row)
    if qty > 0:
        result["requested"] = qty
        result["sufficient"] = row["on_hand"] >= qty
        result["shortfall"] = max(0, qty - row["on_hand"])
    return {"ok": True, "stock": result}


@mcp.tool()
def list_low_stock(threshold: float = 1.0) -> dict:
    """列出 on_hand < safety_stock * threshold 的 SKU。threshold 默认 1.0（低于安全库存）。"""
    rows = [r for r in _STOCK.values() if r["on_hand"] < r["safety_stock"] * threshold]
    return {"ok": True, "count": len(rows), "items": rows}


if __name__ == "__main__":
    mcp.run("stdio")
