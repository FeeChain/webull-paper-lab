"""本机模拟执行端与账本：单元测试 + 跨进程重启恢复（不联网，用假行情）。"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from wbquant.paper.ledger import PaperLedger

PROBE = Path(__file__).with_name("paper_node_probe.py")


def test_ledger_buy_sell_average_cost_and_reload(tmp_path):
    led = PaperLedger.open(tmp_path / "a.json", 10_000)
    led.apply_fill("X", "BUY", 10, 100.0, 0.2, 1, "o1")
    led.apply_fill("X", "BUY", 10, 110.0, 0.22, 2, "o2")
    assert led.positions["X"].qty == 20 and led.positions["X"].avg_px == 105.0
    led.apply_fill("X", "SELL", 5, 120.0, 0.12, 3, "o3")
    assert led.qty("X") == 15
    assert abs(led.cash - (10_000 - 1000.2 - 1100.22 + 599.88)) < 1e-9
    again = PaperLedger.open(tmp_path / "a.json", 10_000)  # 从文件读回
    assert again.cash == led.cash and again.qty("X") == 15 and again.n_fills == 3
    cash, pos = again.replay_journal()  # 流水重算与状态文件一致
    assert abs(cash - again.cash) < 1e-9 and pos == {"X": 15}


def test_ledger_refuses_short_and_removes_closed_positions(tmp_path):
    led = PaperLedger.open(tmp_path / "a.json", 10_000)
    led.apply_fill("X", "BUY", 3, 10.0, 0.0, 1, "o1")
    with pytest.raises(ValueError):
        led.apply_fill("X", "SELL", 4, 10.0, 0.0, 2, "o2")
    led.apply_fill("X", "SELL", 3, 10.0, 0.0, 3, "o3")
    assert "X" not in led.positions


def _run(ledger_dir: Path, **env) -> str:
    out = subprocess.run(
        [sys.executable, str(PROBE), str(ledger_dir)],
        env={**os.environ, **{k: str(v) for k, v in env.items()}},
        capture_output=True,
        text=True,
        timeout=120,
    )
    text = out.stdout + out.stderr
    assert "Traceback" not in text, text[-3000:]
    return text


def _result(text: str) -> tuple[int, float, str]:
    m = re.search(r"RESULT pos=(\S+) cash=(\S+) open=(.*)", text)
    assert m, text[-3000:]
    return int(float(m.group(1))), float(m.group(2)), m.group(3)


def test_paper_account_survives_restart(tmp_path):
    led = tmp_path / "ledgers"
    pos, cash, _ = _result(_run(led, BUY=10))  # 第 1 次启动：按最新价 104 买 10 股，费用 2bp
    assert pos == 10 and abs(cash - (100_000 - 1040 - 0.21)) < 0.01
    pos, cash2, owner = _result(_run(led))  # 第 2 次启动：什么都不做，持仓和现金都恢复，且归属本策略
    assert pos == 10 and cash2 == cash and "Probe-P" in owner and "EXTERNAL" not in owner
    pos, cash3, _ = _result(_run(led, SELL=4))  # 第 3 次启动：卖 4 股
    assert pos == 6 and abs(cash3 - (cash + 416 - 0.08)) < 0.01
    text = _run(led, SELL=7)  # 卖超过持仓：被执行端拒绝，不允许做空
    assert "DENIED cannot sell 7 SPY" in text
    final = PaperLedger.open(led / "probe.json", 100_000)
    assert final.qty("SPY") == 6 and final.n_fills == 2
