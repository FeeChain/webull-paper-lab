"""模拟盘排行榜：读取每个 agent 写下的 quant/paper/<agent>/{equity,fill,reject}.jsonl，按收益排序。

用法：
  .venv/bin/python scripts/leaderboard.py
  .venv/bin/python scripts/leaderboard.py --book trial2     # 指定账本（默认 main）

所有数字都来自虚拟账户，与真实账户无关。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wbquant.metrics import summarize_daily  # noqa: E402
from wbquant.strategies.agents import AGENT_NAMES_CN  # noqa: E402

PAPER_DIR = Path(__file__).resolve().parents[1] / "paper"
START_CASH = 100_000


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass  # 进程被中断时最后一行可能不完整
    return rows


def agent_row(agent_dir: Path) -> dict:
    equity = read_jsonl(agent_dir / "equity.jsonl")
    fills = read_jsonl(agent_dir / "fill.jsonl")
    rejects = read_jsonl(agent_dir / "reject.jsonl")
    name = agent_dir.name
    row = {"agent": name, "label": AGENT_NAMES_CN.get(name, name), "fills": len(fills), "rejects": len(rejects)}
    if not equity:
        return row
    last = equity[-1]
    daily: dict[date, float] = {}
    for e in equity:
        daily[datetime.fromisoformat(e["time_et"]).date()] = e["equity"]
    days = sorted(daily.items())
    s = summarize_daily(days, start_value=START_CASH) if len(days) >= 2 else {}
    prev = days[-2][1] if len(days) >= 2 else START_CASH
    row.update(
        equity=last["equity"],
        cash=last["cash"],
        positions=last.get("positions", {}),
        updated=last["time_et"][:16],
        total_return=last["equity"] / START_CASH - 1,
        day_return=last["equity"] / prev - 1,
        max_drawdown=s.get("max_drawdown"),
        fees=sum(f.get("commission", 0.0) for f in fills),
    )
    return row


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", default="main", help="账本名（quant/paper/<book>）")
    args = ap.parse_args()
    run = PAPER_DIR / args.book
    if not run.exists():
        print(f"还没有模拟盘记录：{run}")
        return 1
    rows = [agent_row(d) for d in sorted(run.iterdir()) if d.is_dir() and d.name != "ledgers"]
    rows.sort(key=lambda r: -r.get("total_return", float("-inf")))

    print(f"模拟盘排行榜（虚拟账户，每个 ${START_CASH:,} 起）  账本：{run.name}\n")
    print(f"{'#':<3}{'agent':<14}{'净值':>12}{'总收益':>9}{'今日':>8}{'最大回撤':>9}{'成交':>6}{'费用':>8}  更新时间(ET)      持仓")
    for i, r in enumerate(rows, 1):
        if "equity" not in r:
            print(f"{i:<3}{r['label']:<14}  （还没有净值记录）")
            continue
        mdd = f"{r['max_drawdown']:.1%}" if r.get("max_drawdown") is not None else "-"
        pos = ", ".join(f"{k}×{v}" for k, v in sorted(r["positions"].items())) or "空仓"
        warn = f"  ⚠ 拒单 {r['rejects']}" if r["rejects"] else ""
        print(
            f"{i:<3}{r['label']:<14}{r['equity']:>12,.0f}{r['total_return']:>9.2%}{r['day_return']:>8.2%}"
            f"{mdd:>9}{r['fills']:>6}{r['fees']:>8.2f}  {r['updated']:<17} {pos}{warn}"
        )
    print("\n说明：日线策略收盘后决策、次日 9:35 ET 后成交；日内策略每 5 分钟决策、收盘前清仓。")
    print("与基准（持有 SPY / SMH）比较才有意义；短期排名主要是运气。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
