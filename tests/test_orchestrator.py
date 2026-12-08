"""判定分级的不变量测试。

设计原则（来自费用预检的教训）：
  1. 确定不合格 → reject，不进人工队列（否则人工被噪音淹没）
  2. 判不了 / 缺字段 → needs_human，不自动放行
  3. 越线 → needs_human，且必须落盘可续跑
  4. 子 agent 越权调工具 → 本地拦掉，不发请求
  5. 任何一次调用都要留审计，失败也留

这些断言是「语义闸门」：改规则时如果打穿了，测试必须红。
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ORCH = ROOT / "orchestrator.py"
PY = sys.executable


def run(*args: str, env_clean: bool = True) -> dict:
    """跑一次编排器，返回解析后的 JSON。"""
    cmd = [PY, str(ORCH), *args, "--json"]
    proc = subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT)
    assert proc.returncode == 0, f"exit {proc.returncode}\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.fixture(autouse=True)
def clean_state():
    """每个用例前清掉队列与审计，保证可复现。"""
    for name in ("approval_queue.jsonl", "audit.jsonl"):
        p = ROOT / "evidence" / name
        if p.exists():
            p.unlink()
    yield
    for name in ("approval_queue.jsonl", "audit.jsonl"):
        p = ROOT / "evidence" / name
        if p.exists():
            p.unlink()


# ---------------------------------------------------------------- 判定分级

def test_small_order_auto_approved():
    r = run("run", "SO-1002", "SKU-A100", "10")
    assert r["decision"] == "approve"
    assert r["pending_approval_id"] is None
    assert r["errors"] == []


def test_stock_shortage_rejected_not_queued():
    """库存不足是确定不合格，不能进人工队列。"""
    r = run("run", "SO-1002", "SKU-A100", "500")
    assert r["decision"] == "reject"
    assert r["pending_approval_id"] is None
    assert "库存不足" in r["reasons"][0]


def test_unknown_order_rejected_not_queued():
    """对象不存在 ≠ 判不了。不存在就拒，不进审批。"""
    r = run("run", "SO-9999", "SKU-A100", "10")
    assert r["decision"] == "reject"
    assert r["pending_approval_id"] is None
    assert "NOT_FOUND" in r["reasons"][0]
    # 但失败必须被记录，不能静默
    assert r["errors"] and "SO-9999" in r["errors"][0]


def test_unknown_sku_rejected_not_queued():
    r = run("run", "SO-1001", "SKU-ZZZ", "10")
    assert r["decision"] == "reject"
    assert r["pending_approval_id"] is None
    assert "inventory" in r["reasons"][0]


def test_cancelled_order_rejected():
    r = run("run", "SO-1004", "SKU-C900", "1")
    assert r["decision"] == "reject"
    assert "已取消" in r["reasons"][0]


def test_zero_stock_rejected():
    r = run("run", "SO-1005", "SKU-B050", "5")
    assert r["decision"] == "reject"
    assert "库存不足" in r["reasons"][0]


def test_above_limit_goes_to_human():
    """超免审线 → 转人工，且必须落盘。"""
    r = run("run", "SO-1003", "SKU-A100", "50")
    assert r["decision"] == "needs_human"
    assert r["pending_approval_id"]
    q = ROOT / "evidence" / "approval_queue.jsonl"
    assert q.exists()
    rows = [json.loads(x) for x in q.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(rows) == 1
    assert rows[0]["status"] == "pending"
    assert rows[0]["payload"] == {"order_id": "SO-1003", "sku": "SKU-A100", "qty": 50}


# ---------------------------------------------------------------- 审批闭环

def test_approval_resumes_and_approves():
    """批准后重跑 → approve，队列状态变 approved，不再挂起。"""
    r1 = run("run", "SO-1003", "SKU-A100", "50")
    aid = r1["pending_approval_id"]
    assert aid

    r2 = run("approve", aid, "主管确认")
    assert r2["decision"] == "approve"
    assert r2["pending_approval_id"] is None
    assert "人工批准" in " ".join(r2["reasons"])
    assert any("human" in k for k in r2["audit"]["by_agent"])

    rows = [json.loads(x) for x in
            (ROOT / "evidence" / "approval_queue.jsonl").read_text(encoding="utf-8").splitlines()
            if x.strip()]
    assert rows[0]["status"] == "approved"
    # 二次批准同一单必须被拒（不能重复放行）。CLI 以非零码 + 明确提示表示。
    again = subprocess.run([PY, str(ORCH), "approve", aid, "重复", "--json"],
                           capture_output=True, text=True, cwd=ROOT)
    assert again.returncode == 1
    assert "不存在或已处理" in again.stdout


def test_rejection_closes_queue_entry():
    r1 = run("run", "SO-1003", "SKU-A100", "50")
    aid = r1["pending_approval_id"]
    subprocess.run([PY, str(ORCH), "reject", aid, "金额存疑"], cwd=ROOT,
                   capture_output=True, text=True, check=True)
    rows = [json.loads(x) for x in
            (ROOT / "evidence" / "approval_queue.jsonl").read_text(encoding="utf-8").splitlines()
            if x.strip()]
    assert rows[0]["status"] == "rejected"


# ---------------------------------------------------------------- 子 agent 边界

def test_subagent_cannot_call_outside_whitelist():
    """orders 子 agent 不能调库存工具——越权在本地拦，不该发到 server。"""
    sys.path.insert(0, str(ROOT))
    from orchestrator import Audit, SubAgent, _params
    from contextlib import AsyncExitStack

    async def _go():
        audit = Audit(path=ROOT / "evidence" / "audit.jsonl", run_id="t")
        async with AsyncExitStack() as stack:
            sub = await SubAgent("orders", _params("northwind_server.py"),
                                 {"get_order"}, audit, stack).__aenter__()
            res = await sub.call("check_stock", {"sku": "SKU-A100"})
            return res, audit

    res, audit = asyncio.run(_go())
    assert res["error"] == "TOOL_NOT_ALLOWED"
    assert audit.events[-1]["error"] == "TOOL_NOT_ALLOWED"


# ---------------------------------------------------------------- 观测

def test_every_call_is_audited():
    r = run("run", "SO-1002", "SKU-A100", "10")
    assert r["audit"]["total_calls"] >= 3          # orders + inventory + policy
    assert r["audit"]["failed_calls"] == 0
    log = (ROOT / "evidence" / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(log) >= 3
    ev = json.loads(log[0])
    for key in ("ts", "run_id", "agent", "tool", "ok"):
        assert key in ev


def test_failed_calls_are_audited():
    r = run("run", "SO-9999", "SKU-A100", "10")
    assert r["audit"]["failed_calls"] >= 1
    log = [json.loads(x) for x in
           (ROOT / "evidence" / "audit.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    assert any(e["ok"] is False for e in log)
