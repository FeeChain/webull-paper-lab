"""研究用：基金的比例是一开始定死，还是中间会调整？（2026-12-14）

方法：假设基金从过去某天起一直拿着和 12-11 官方持仓完全一样的股数、一股不动，
用每只股票的日线倒推这个"不动的篮子"每天涨跌多少，和基金自己的日线比。
- 每天的差很小：这段时间基金没有买卖，比例只是跟着股价自己变。
- 某天起差变大：那天前后基金调整过持仓。
数据：道富官网 12-11 持仓（research/fund_holdings/raw/2026-12-14/ssga/）、quant/data/catalog 的 Webull 日线（复权，含分红）。

用法：quant/.venv/bin/python -I research/fund_drift_check.py
"""

from __future__ import annotations

import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "research"))
import cost_compare as cc  # noqa: E402  复用持仓解析和日线读取

FUNDS = ("XLK", "XLE", "SPY")


def main() -> int:
    out = {}
    for fund in FUNDS:
        raw = cc.basket(fund)
        px = {t: cc.series(t) for t in raw}
        missing = {t: raw[t] for t, s in px.items() if not s}
        px = {t: s for t, s in px.items() if s}
        fpx = cc.series(fund)
        days = sorted(d for d in fpx if d >= cc.TODAY.replace(year=cc.TODAY.year - 1))
        tot = sum(raw[t] for t in px)
        shares = {t: raw[t] / tot / px[t][cc.TODAY] for t in px}  # 12-11 的股数（按 1 美元篮子算）
        diff = []
        for a, b in zip(days, days[1:]):
            have = [t for t in px if a in px[t] and b in px[t]]
            va = sum(shares[t] * px[t][a] for t in have)
            vb = sum(shares[t] * px[t][b] for t in have)
            diff.append((b, (fpx[b] / fpx[a] - 1) - (vb / va - 1)))
        by_month = defaultdict(list)
        for d, x in diff:
            by_month[d.strftime("%Y-%m")].append(abs(x))
        print(f"\n==== {fund}：{len(px)} 只有股价，没有股价的 {missing}（合计 {sum(missing.values()):.2%}） ====")
        print("每月：基金真实涨跌和'12-11 股数不动'倒推的涨跌，每天差多少（中位数，单位：百分点）")
        for m, xs in sorted(by_month.items()):
            print(f"  {m}  {statistics.median(xs) * 100:.3f}  最大 {max(xs) * 100:.2f}")
        top = sorted(diff, key=lambda x: -abs(x[1]))[:8]
        print("差最大的 8 天：", ", ".join(f"{d} {x * 100:+.2f}" for d, x in sorted(top)))
        # 从每个月初持有到 12-11：累计差
        cum = []
        for m in sorted(by_month):
            d0 = next(d for d in days if d.strftime("%Y-%m") == m)
            have = [t for t in px if d0 in px[t]]
            v0 = sum(shares[t] * px[t][d0] for t in have)
            v1 = sum(shares[t] * px[t][cc.TODAY] for t in have)
            cum.append((d0.isoformat(), (fpx[cc.TODAY] / fpx[d0] - 1) - (v1 / v0 - 1)))
        print("从这天持有到 12-11，基金真实收益 − 不动篮子收益：", ", ".join(f"{d} {x * 100:+.2f}" for d, x in cum))
        out[fund] = {"missing": missing, "monthly_median_abs_pp": {m: statistics.median(xs) * 100 for m, xs in by_month.items()},
                     "top_days": [(d.isoformat(), x * 100) for d, x in top], "cum_gap_to_1211_pp": [(d, x * 100) for d, x in cum]}
    path = ROOT / "research" / "fund_drift_check_2026-12-14.json"
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print("\n已写：", path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
