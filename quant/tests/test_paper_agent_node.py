"""完整节点（假行情、不联网）：日线 agent 启动时补做漏掉的收盘决定，并由引擎写 mark.json 估值。"""

import json
import os
import subprocess
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from wbquant.paper.ledger import PaperLedger

PROBE = Path(__file__).with_name("paper_agent_probe.py")
ET = ZoneInfo("America/New_York")


def last_settled_close() -> date:
    """最近一个已经收盘并过了 10 分钟的工作日（数据端只推送这样的日线）。"""
    now = datetime.now(timezone.utc)
    d = now.astimezone(ET).date()
    while d.weekday() >= 5 or datetime.combine(d, time(16, 10), tzinfo=ET) > now:
        d -= timedelta(days=1)
    return d


def run(book: Path, agent: str) -> str:
    out = subprocess.run([sys.executable, str(PROBE), str(book), agent], env=dict(os.environ),
                         capture_output=True, text=True, timeout=120)
    text = out.stdout + out.stderr
    assert "Traceback" not in text and "ERROR" not in text, text[-3000:]
    return text


def lines(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []


def test_restart_catches_up_missed_close_and_writes_engine_mark(tmp_path):
    day = last_settled_close()
    prev = day - timedelta(days=1)
    while prev.weekday() >= 5:
        prev -= timedelta(days=1)
    # 像周五晚上那样：账本有持仓，状态里最后一次决定是前一个交易日（旧格式，没有 _last_decided）
    led = PaperLedger.open(tmp_path / "ledgers" / "benchmark.json", 100_000)
    led.apply_fill("SPY", "BUY", 134, 703.79, 18.86, 1, "seed")
    rec = tmp_path / "benchmark"
    rec.mkdir(parents=True)
    rec.joinpath("state.json").write_text(json.dumps({"_deferred": None, "_deferred_day": {"__date__": prev.isoformat()}, "bars_seen": 1}))

    text = run(tmp_path, "benchmark")
    assert "catch-up" in text, text[-2000:]
    # 补做了 day 收盘的决定：持有 SPY 不用调仓，所以没有 decision 记录，但记了这天收盘的净值、调仓计数 +1
    assert [r["time_et"][:16] for r in lines(rec / "equity.jsonl")] == [f"{day.isoformat()}T16:00"]
    assert lines(rec / "decision.jsonl") == []
    st = json.loads((rec / "state.json").read_text())
    assert st["_last_decided"] == {"__date__": day.isoformat()} and st["bars_seen"] == 2
    mark = json.loads((rec / "mark.json").read_text())
    ledger = json.loads((tmp_path / "ledgers" / "benchmark.json").read_text())
    assert ledger["positions"]["SPY"]["qty"] == 134  # 没有成交：周五的决定要等下一个交易日 9:35 才执行
    assert mark["cash"] == round(ledger["cash"], 2) and mark["positions"]["SPY"]["qty"] == 134
    assert mark["equity"] == round(ledger["cash"] + 134 * mark["prices"]["SPY"][0], 2)

    # 再启动一次：这根收盘已经决定过，不重复
    text = run(tmp_path, "benchmark")
    assert "catch-up" not in text and "first start" not in text
    assert len(lines(rec / "equity.jsonl")) == 1
    assert json.loads((rec / "state.json").read_text())["bars_seen"] == 2


def test_first_start_of_a_candidate_agent_decides_and_marks(tmp_path):
    text = run(tmp_path, "invvol_energy")
    assert "first start" in text, text[-2000:]
    rec = tmp_path / "invvol_energy"
    assert len(lines(rec / "decision.jsonl")) == 1
    mark = json.loads((rec / "mark.json").read_text())
    assert mark["equity"] == 100_000 and mark["positions"] == {} and len(mark["prices"]) == 10


def _rate_probe(tmp_path, mode: str) -> dict:
    probe = Path(__file__).with_name("paper_rate_probe.py")
    out = subprocess.run([sys.executable, str(probe), str(tmp_path / mode), mode], env=dict(os.environ),
                         capture_output=True, text=True, timeout=120, cwd=str(Path(__file__).resolve().parents[1]))
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_paper_node_takes_more_than_100_orders_at_once(tmp_path):
    """模拟盘 39 个 agent 共用一个风控，9:35 同时建仓会超过 Nautilus 默认的每秒 100 笔（2026-12-12 发现）。
    默认设置下 150 笔里有 50 笔被拒；模拟盘用的 live_risk_engine_config 下 150 笔全部成交。"""
    assert _rate_probe(tmp_path, "default") == {"denied": 50, "rejected": 0, "fills": 100}
    assert _rate_probe(tmp_path, "live") == {"denied": 0, "rejected": 0, "fills": 150}
