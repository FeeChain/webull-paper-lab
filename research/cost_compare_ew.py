"""研究用：等权篮子（每只放一样多的钱）自己买 vs 买等权基金（2026-12-14）。

我们的回测和"等权最靠谱"说的是等权，对应基金 RSP（标普 500 等权，景顺）。
成员名单用道富 12-11 持仓文件（SPY=标普 500、XLK=科技、XLE=能源），只取名单，不用它们的比例。
取整规则：办法 B（纯四舍五入，不到 0.5 股不买，用户 12-14 定）。
检验：
1. 取整后的篮子 vs 精确等权，各持有 1 年的收益差（49 个窗口，同 cost_compare.py）。
2. 精确等权"买了不动" vs "每季度调回等权"，5 年收益差：等权必须定期调回，这一项看不调会差多少。
RSP 官方数据（景顺官网 12-14 读取，截至 2026-11-30）：年费 0.20%；5 年基金 9.02%、指数 9.22%；指数和基金每季度调回等权。

用法：quant/.venv/bin/python -I research/cost_compare_ew.py
"""

from __future__ import annotations

import bisect
import json
import statistics
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "research"))
import cost_compare as cc  # noqa: E402

NAMES = {"SPY": "标普 500 等权", "XLK": "科技等权", "XLE": "能源等权"}


def quarterly_vs_hold(px, members, cal):
    """精确等权：买了不动 vs 每季度第一个交易日调回等权，5 年总收益。只用整段都有价格的股票。"""
    full = [t for t in members if cal[0] in px[t] and cal[-1] in px[t]]
    hold = sum(px[t][cal[-1]] / px[t][cal[0]] for t in full) / len(full) - 1
    qs = [d for i, d in enumerate(cal) if i == 0 or (d.month != cal[i - 1].month and d.month in (1, 4, 7, 10))] + [cal[-1]]
    v = 1.0
    for a, b in zip(qs, qs[1:]):
        have = [t for t in full if a in px[t] and b in px[t]]
        v *= sum(px[t][b] / px[t][a] for t in have) / len(have)
    return len(full), hold, v - 1, len(qs) - 1


def main() -> int:
    cal = sorted(cc.load_closes("SPY")[0])
    starts = [d for i, d in enumerate(cal) if (i == 0 or d.month != cal[i - 1].month) and d + timedelta(days=365) <= cal[-1]]
    windows = [(s, cal[bisect.bisect_left(cal, s + timedelta(days=365))]) for s in starts]
    yrs = (cal[-1] - cal[0]).days / 365.25
    out = {}
    for fund in ("SPY", "XLK", "XLE"):
        members = cc.basket(fund)
        px = {t: cc.series(t) for t in members}
        px = {t: s for t, s in px.items() if s}
        n = len(px)
        w = {t: 1 / n for t in px}
        p = {t: px[t][cc.TODAY] for t in px}
        prices = sorted(p.values())
        print(f"\n==== {NAMES[fund]}：{n} 只有股价；股价中位 {statistics.median(prices):,.0f}、最高 {prices[-1]:,.0f} 美元 ====")
        rows = []
        for c in cc.CAPITALS:
            each = c / n
            sh = {t: int(each / p[t] + 0.5) for t in px}
            spend = sum(sh[t] * p[t] for t in px)
            w2 = {t: sh[t] * p[t] / spend for t in px}
            dev = 0.5 * sum(abs(w2[t] - w[t]) for t in px)
            dropped = sum(1 for t in px if sh[t] == 0)
            gaps = [cc.hold_return(w2, px, a, b) - cc.hold_return(w, px, a, b) for a, b in windows]
            fe, fa = cc.hold_return(w, px, cal[0], cal[-1]), cc.hold_return(w2, px, cal[0], cal[-1])
            r = {"capital": c, "per_stock": each, "spend": spend, "bought": n - dropped, "dropped": dropped, "deviation": dev,
                 "gap_1y_median_abs": statistics.median(abs(g) for g in gaps), "gap_1y_worst": max(gaps, key=abs),
                 "gap_1y_over_1pp": sum(abs(g) > 0.01 for g in gaps),
                 "cagr_gap_5y": (1 + fa) ** (1 / yrs) - (1 + fe) ** (1 / yrs), "rsp_fee_year": spend * 0.002}
            rows.append(r)
            print(f"{c:>9,} 美元 | 每只 {each:,.0f}；买 {n - dropped} 只、不买 {dropped} 只；实际花 {spend:,.0f}；比例偏差 {dev:.1%}"
                  f" | 1 年收益差 中位 {r['gap_1y_median_abs']:.2%} 最大 {r['gap_1y_worst']:+.2%} 超过1个百分点 {r['gap_1y_over_1pp']}/49"
                  f" | 5 年每年差 {r['cagr_gap_5y']:+.2%}")
        k, hold, qtr, nq = quarterly_vs_hold(px, list(px), cal)
        print(f"  精确等权 5 年（{k} 只整段有数据）：买了不动 {hold:+.1%}（每年 {(1 + hold) ** (1 / yrs) - 1:.2%}），"
              f"每季度调回等权 {qtr:+.1%}（每年 {(1 + qtr) ** (1 / yrs) - 1:.2%}），调了 {nq} 次")
        out[fund] = {"n": n, "rows": rows, "hold_vs_quarterly": {"n": k, "hold": hold, "quarterly": qtr, "rebalances": nq}}
    path = ROOT / "research" / "cost_compare_ew_2026-12-14.json"
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print("\n已写：", path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
