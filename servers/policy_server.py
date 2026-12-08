"""Policy MCP server —— 发货审批规则（纯确定性，不调模型）。

演示用人机协同里的「规则层」：
  - check_shipment_policy(order, stock) -> decision ∈ {approve, needs_human, reject}
  - 规则本身不依赖模型判断，模型只负责解释。

设计要点（来自费用预检的教训）：
  证据不足 ≠ 违规。缺信息时走 needs_human，不自动 reject。
"""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

mcp = MCPServer(
    name="shipping-policy",
    title="Shipping Policy (deterministic)",
    version="0.1.0",
)

# 单笔免审金额上限（元）
AUTO_APPROVE_LIMIT = 100_000
# 超过这个金额必须有主管批
HUMAN_LIMIT = 500_000


@mcp.tool()
def check_shipment_policy(order: dict, stock: dict, error_codes: list[str] | None = None) -> dict:
    """按订单与库存返回发货建议。

    order: get_order 返回的 order 对象（需含 amount_cny / status / customer）
    stock: check_stock 返回的 stock 对象（需含 on_hand / requested / sufficient）
    error_codes: 子 agent 的失败码列表，形如 ["NOT_FOUND:orders"]。
                 用于区分「确定不存在」与「查不到/缺字段」——
                 前者直接 reject，后者才转人工。

    返回 decision: approve | needs_human | reject，附 reasons 列表。
    """
    reasons: list[str] = []
    error_codes = error_codes or []

    # 0) 确定的不合格：对象根本不存在，不是「判不了」
    for code in error_codes:
        kind, _, src = code.partition(":")
        if kind in {"NOT_FOUND", "TOOL_NOT_ALLOWED"}:
            return {
                "decision": "reject",
                "reasons": [f"{src or 'upstream'} 返回 {kind}：目标不存在或无权限，不进入审批"],
                "rule_version": "2026-12-07",
            }

    amount = order.get("amount_cny")
    status = order.get("status")
    on_hand = stock.get("on_hand")
    requested = stock.get("requested")

    # 1) 查不到 / 缺信息一律转人工，不猜
    missing = [k for k, v in (
        ("amount_cny", amount), ("status", status), ("on_hand", on_hand),
    ) if v is None]
    if missing or any(c.startswith(("UPSTREAM_ERROR", "TOOL_EXCEPTION")) for c in error_codes):
        return {
            "decision": "needs_human",
            "reasons": [f"缺少字段 {missing} 或上游异常，无法自动判定"],
            "rule_version": "2026-12-07",
        }

    # 2) 硬拒绝：已取消 / 库存不足且无法补
    if status == "cancelled":
        return {"decision": "reject", "reasons": ["订单已取消"],
                "rule_version": "2026-12-07"}

    if requested and stock.get("sufficient") is False:
        reasons.append(
            f"库存不足：需 {requested}，在库 {on_hand}，缺 {stock.get('shortfall', 0)}"
        )

    # 3) 金额分级
    if amount > HUMAN_LIMIT:
        reasons.append(f"金额 {amount} 超过主管审批线 {HUMAN_LIMIT}")
    elif amount > AUTO_APPROVE_LIMIT:
        reasons.append(f"金额 {amount} 超过免审线 {AUTO_APPROVE_LIMIT}，需人工确认")

    if any("库存不足" in r for r in reasons):
        decision = "reject"
    elif reasons:
        decision = "needs_human"
    else:
        decision = "approve"
        reasons.append(f"金额 {amount} 在免审线内，库存充足")

    return {"decision": decision, "reasons": reasons, "rule_version": "2026-12-07"}


if __name__ == "__main__":
    mcp.run("stdio")
