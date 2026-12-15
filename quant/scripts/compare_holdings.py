"""研究用：把"一直拿着"的各种选择放在同一段历史里比——单只基金、股债/现金搭配、几个经典组合。

只读本地数据目录里的日线（Webull 复权价，已含分红再投入），不联网、不读 key。
输出每个选择在两个区间的：总收益、年化、最大回撤、年化波动、收益/回撤比、每年收益。
- 区间 1：2021-12-20 → 数据最后一天（约 5 年，含 2022 年股债双杀）
- 区间 2：2023-02-01 → 数据最后一天（和策略回测同一段）
组合按月初再平衡回目标比例，不计交易成本（每月一次、每边几个基点，影响很小）。

用法：.venv/bin/python scripts/compare_holdings.py [--out reports/xxx.json]
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from make_index_config import load_closes  # noqa: E402

# (代码, 中文名, 分组)
FUNDS = [
    ("BIL", "1-3 个月美国国债（≈现金）", "现金与债券"),
    ("SHY", "1-3 年美国国债", "现金与债券"),
    ("IEF", "7-10 年美国国债", "现金与债券"),
    ("TLT", "20 年以上美国国债", "现金与债券"),
    ("AGG", "美国综合债券", "现金与债券"),
    ("TIP", "通胀保值国债", "现金与债券"),
    ("LQD", "投资级公司债", "现金与债券"),
    ("HYG", "高收益公司债", "现金与债券"),
    ("AOM", "一只基金：股 40 / 债 60", "股债配置基金"),
    ("AOR", "一只基金：股 60 / 债 40", "股债配置基金"),
    ("AOA", "一只基金：股 80 / 债 20", "股债配置基金"),
    ("SPY", "标普 500（市值加权）", "美股宽基"),
    ("VTI", "美国全市场", "美股宽基"),
    ("DIA", "道琼斯 30", "美股宽基"),
    ("QQQ", "纳斯达克 100", "美股宽基"),
    ("RSP", "标普 500 等权", "美股宽基"),
    ("MDY", "标普 400 中盘", "美股宽基"),
    ("IJR", "标普 600 小盘", "美股宽基"),
    ("IWM", "罗素 2000 小盘", "美股宽基"),
    ("VT", "全球股票", "全球与海外"),
    ("EFA", "发达市场（不含美国）", "全球与海外"),
    ("VXUS", "美国以外全部", "全球与海外"),
    ("EEM", "新兴市场", "全球与海外"),
    ("USMV", "美股最小波动", "因子基金"),
    ("SPLV", "标普 500 低波动 100 只", "因子基金"),
    ("QUAL", "美股质量因子", "因子基金"),
    ("MTUM", "美股动量因子", "因子基金"),
    ("VLUE", "美股价值因子", "因子基金"),
    ("SCHD", "美股高股息", "因子基金"),
    ("VIG", "美股股息增长", "因子基金"),
    ("GLD", "黄金", "黄金"),
    ("SMH", "半导体", "行业（事后挑的，仅供参照）"),
    ("XLK", "信息技术", "行业（事后挑的，仅供参照）"),
    ("XLU", "公用事业", "行业（事后挑的，仅供参照）"),
    ("XLE", "能源", "行业（事后挑的，仅供参照）"),
    ("XLV", "医疗", "行业（事后挑的，仅供参照）"),
    ("XLP", "必需消费", "行业（事后挑的，仅供参照）"),
]

# 自己搭的组合：{代码: 比例}，每月初再平衡
MIXES = [
    ("标普 500 80% + 现金 20%", {"SPY": 0.8, "BIL": 0.2}),
    ("标普 500 60% + 现金 40%", {"SPY": 0.6, "BIL": 0.4}),
    ("标普 500 60% + 综合债 40%", {"SPY": 0.6, "AGG": 0.4}),
    ("标普 500 60% + 中期国债 40%", {"SPY": 0.6, "IEF": 0.4}),
    ("标普 500 80% + 黄金 20%", {"SPY": 0.8, "GLD": 0.2}),
    ("标普 500 60% + 黄金 20% + 现金 20%", {"SPY": 0.6, "GLD": 0.2, "BIL": 0.2}),
    ("全球股票 60% + 综合债 40%", {"VT": 0.6, "AGG": 0.4}),
    ("永久组合：股、长债、黄金、现金各 25%", {"SPY": 0.25, "TLT": 0.25, "GLD": 0.25, "BIL": 0.25}),
]

WINDOWS = [("5 年", date(2021, 12, 20)), ("和策略回测同一段", date(2023, 2, 1))]


def series(sym: str) -> dict[date, float]:
    got = load_closes(sym)
    if not got:
        raise SystemExit(f"{sym} 没有本地数据，先用 download_history.py 下载")
    days, closes, _ = got
    return dict(zip(days, closes))


def mix_curve(weights: dict[str, float], days: list[date], px: dict[str, dict[date, float]]) -> list[float]:
    """每月第一个交易日按目标比例再平衡，返回每日净值（起点 1）。"""
    value, units, out, month = 1.0, {}, [], None
    for d in days:
        if units:
            value = sum(units[s] * px[s][d] for s in units)
        if d.month != month:  # 月初（含第一天）再平衡
            units = {s: value * w / px[s][d] for s, w in weights.items()}
            month = d.month
        out.append(value)
    return out


def stats(days: list[date], curve: list[float]) -> dict:
    n_years = (days[-1] - days[0]).days / 365.25
    total = curve[-1] / curve[0] - 1
    peak, mdd = curve[0], 0.0
    for v in curve:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)
    rets = [b / a - 1 for a, b in zip(curve, curve[1:])]
    mu = sum(rets) / len(rets)
    vol = math.sqrt(sum((r - mu) ** 2 for r in rets) / (len(rets) - 1)) * math.sqrt(252)
    cagr = (1 + total) ** (1 / n_years) - 1
    years = {}
    for y in sorted({d.year for d in days}):
        idx = [i for i, d in enumerate(days) if d.year == y]
        start = curve[idx[0] - 1] if idx[0] > 0 else curve[0]  # 上一年最后一天收盘起算
        years[str(y)] = curve[idx[-1]] / start - 1
    return {"total": total, "cagr": cagr, "max_dd": mdd, "vol": vol, "calmar": cagr / -mdd if mdd < 0 else None, "years": years}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()
    syms = sorted({s for s, _, _ in FUNDS} | {s for _, w in MIXES for s in w})
    px = {s: series(s) for s in syms}
    common = sorted(set.intersection(*(set(v) for v in px.values())))
    result = {"data_end": str(common[-1]), "windows": {}}
    for wname, start in WINDOWS:
        days = [d for d in common if d >= start]
        rows = []
        for sym, cn, group in FUNDS:
            rows.append({"name": f"{cn}（{sym}）", "group": group, **stats(days, [px[sym][d] for d in days])})
        for cn, w in MIXES:
            rows.append({"name": cn, "group": "自己搭的组合（每月再平衡）", **stats(days, mix_curve(w, days, px))})
        result["windows"][wname] = {"start": str(days[0]), "end": str(days[-1]), "rows": rows}
        print(f"\n===== {wname}：{days[0]} → {days[-1]} =====")
        print(f"{'选择':<34}{'总收益':>8}{'年化':>8}{'最大回撤':>9}{'波动':>7}{'收益/回撤':>9}  " + "  ".join(rows[0]["years"]))
        for r in rows:
            cal = f"{r['calmar']:.2f}" if r["calmar"] is not None else "-"
            ys = "  ".join(f"{v:+.0%}" for v in r["years"].values())
            print(f"{r['name']:<34}{r['total']:>+8.0%}{r['cagr']:>+8.1%}{r['max_dd']:>+9.1%}{r['vol']:>7.0%}{cal:>9}  {ys}")
    if args.out:
        args.out.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n已写：{args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
