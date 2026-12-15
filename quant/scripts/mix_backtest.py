"""组合回测：AI 股和其他行业按固定比例混合，每年调回一次比例（用户 2026-12-11 的问题）。

不跑策略、不连 Webull，只读本地数据：
- AI 股篮子 = 历史回放账本 paper/replay/bench_ai_ew 的每日净值（17 只 AI/半导体股等权、每月再平衡，已扣 2bp）；
- 其他部分 = 本地日线目录里 ETF 的收盘价（SPY、SMH、XLE 能源、XLV 医疗、XLP 必需消费）。
价格不含分红：SPY、XLE、XLV、XLP 每年分红比 AI 股多，所以混合组合的结果是偏低估的。
调回比例时按换手金额扣成本（默认每边 5bp，比平时的 2bp 保守）。

  .venv/bin/python scripts/make_replay.py      # 先生成回放账本（如果还没有）
  .venv/bin/python scripts/mix_backtest.py
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date, timedelta
from pathlib import Path

QUANT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(QUANT_DIR / "scripts"))

DAY_NS = 86_400_000_000_000
LOW_CORR = {"XLE": 1 / 3, "XLV": 1 / 3, "XLP": 1 / 3}  # 和 AI 股相关性最低的三组（能源、医疗、必需消费）

MIXES: list[tuple[str, dict[str, float]]] = [
    ("全部 AI 股篮子", {"AI": 1.0}),
    ("全部 SMH（半导体 ETF）", {"SMH": 1.0}),
    ("全部 SPY（标普 500）", {"SPY": 1.0}),
    ("AI 50% + SPY 50%", {"AI": 0.5, "SPY": 0.5}),
    ("AI 70% + 低相关 30%", {"AI": 0.7, **{k: 0.3 * v for k, v in LOW_CORR.items()}}),
    ("AI 50% + 低相关 50%", {"AI": 0.5, **{k: 0.5 * v for k, v in LOW_CORR.items()}}),
    ("AI 30% + 低相关 70%", {"AI": 0.3, **{k: 0.7 * v for k, v in LOW_CORR.items()}}),
    ("SMH 50% + 低相关 50%", {"SMH": 0.5, **{k: 0.5 * v for k, v in LOW_CORR.items()}}),
    ("只有低相关三组", dict(LOW_CORR)),
]


def day_of(ts_ns: int) -> int:
    return ts_ns // DAY_NS


def load_ai_basket(book: Path) -> dict[int, float]:
    out: dict[int, float] = {}
    for line in (book / "bench_ai_ew" / "equity.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            out[day_of(r["ts"])] = r["equity"]  # 同一天多条取最后一条
    return out


def load_etfs(symbols: list[str]) -> dict[str, dict[int, float]]:
    import backtest_agents as bt  # noqa: PLC0415
    from nautilus_trader.persistence import ParquetDataCatalog  # noqa: PLC0415

    cat = ParquetDataCatalog(str(bt.CATALOG_DIR))
    out = {}
    for s in symbols:
        bars, _ = bt.load_bars(cat, [s], "1-DAY")
        out[s] = {day_of(b.ts_event): b.close.as_double() for b in bars}
    return out


def simulate(prices: dict[str, list[float]], weights: dict[str, float], years: list[int],
             cost_bps: float, rebalance: bool = True) -> list[float]:
    """prices: 每个部分的每日价格（已对齐）；years: 每天所属年份。返回组合每日净值（起点 1）。"""
    value = {k: w for k, w in weights.items()}
    curve = [1.0]
    for i in range(1, len(years)):
        for k in value:
            value[k] *= prices[k][i] / prices[k][i - 1]
        total = sum(value.values())
        if rebalance and years[i] != years[i - 1]:  # 每年第一个交易日收盘调回目标比例
            target = {k: total * w for k, w in weights.items()}
            turnover = sum(abs(target[k] - value[k]) for k in value)
            total -= turnover * cost_bps / 1e4
            value = {k: total * w for k, w in weights.items()}
        curve.append(total)
    return curve


def stats(curve: list[float], n_days: int) -> dict[str, float]:
    rets = [curve[i] / curve[i - 1] - 1 for i in range(1, len(curve))]
    m = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - m) ** 2 for r in rets) / (len(rets) - 1))
    peak, mdd = curve[0], 0.0
    for v in curve:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)
    yrs = n_days / 365.25
    return {
        "total": curve[-1] / curve[0] - 1,
        "cagr": (curve[-1] / curve[0]) ** (1 / yrs) - 1,
        "mdd": mdd,
        "sharpe": m / sd * math.sqrt(252) if sd else 0.0,
        "vol": sd * math.sqrt(252),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--book", default="replay", help="回放账本名（默认 replay）")
    ap.add_argument("--cost-bps", type=float, default=5.0, help="调回比例时每边成本（默认 5bp）")
    args = ap.parse_args()

    ai = load_ai_basket(QUANT_DIR / "paper" / args.book)
    etfs = load_etfs(["SPY", "SMH", *LOW_CORR])
    days = sorted(set(ai).intersection(*(set(d) for d in etfs.values())))
    epoch = date(1970, 1, 1)
    dates = [epoch + timedelta(days=d) for d in days]
    series = {"AI": [ai[d] for d in days], **{s: [etfs[s][d] for d in days] for s in etfs}}

    def run(start: date, label_rows=MIXES, rebalance=True):
        i0 = next(i for i, d in enumerate(dates) if d >= start)
        sl = {k: v[i0:] for k, v in series.items()}
        yrs = [d.year for d in dates[i0:]]
        n = (dates[-1] - dates[i0]).days
        return [(name, stats(simulate(sl, w, yrs, args.cost_bps, rebalance), n)) for name, w in label_rows]

    print(f"区间 {dates[0]} → {dates[-1]}（{len(dates)} 个交易日），每年第一个交易日调回比例，每边成本 {args.cost_bps:g}bp；"
          "ETF 价格不含分红（对 SPY 和低相关三组不利）")
    print("低相关三组 = XLE 能源 + XLV 医疗 + XLP 必需消费，各占 1/3；AI 股篮子是今天挑的 17 只，有后见之明\n")
    print(f"{'组合':<22}{'总收益':>9}{'年化':>8}{'最大回撤':>9}{'夏普':>7}{'波动率':>8}")
    for name, s in run(dates[0]):
        print(f"{name:<22}{s['total']:>9.1%}{s['cagr']:>8.1%}{s['mdd']:>9.1%}{s['sharpe']:>7.2f}{s['vol']:>8.1%}")

    print("\n起点不同（年化 / 最大回撤）：")
    starts = [date(y, 1, 1) for y in (2022, 2023, 2024, 2025)]
    pick = [m for m in MIXES if m[0] in ("全部 AI 股篮子", "AI 50% + 低相关 50%", "SMH 50% + 低相关 50%", "全部 SPY（标普 500）")]
    print(f"{'组合':<22}" + "".join(f"{str(s.year) + ' 起':>18}" for s in starts))
    res = [run(s, pick) for s in starts]
    for j, (name, _) in enumerate(pick):
        print(f"{name:<22}" + "".join(f"{r[j][1]['cagr']:>9.1%} /{r[j][1]['mdd']:>7.1%}" for r in res))

    print("\n不调回比例（买了就不管）对比每年调回：")
    for name, w in MIXES[4:7]:
        a = run(dates[0], [(name, w)])[0][1]
        b = run(dates[0], [(name, w)], rebalance=False)[0][1]
        print(f"{name:<22} 每年调回 {a['total']:>7.1%}（回撤 {a['mdd']:.1%}）   不调 {b['total']:>7.1%}（回撤 {b['mdd']:.1%}）")


if __name__ == "__main__":
    main()
