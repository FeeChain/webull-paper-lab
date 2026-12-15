"""研究用：选定一篮子股票后，"自己一只只买" vs "买一只基金"（2026-12-14，第 2 版）。

自己买的规则（用户 12-14 定，不用零碎股），两种并排比较：
- min1：每只按目标金额 ÷ 股价四舍五入到整股，不到 1 股的买 1 股（第 2 版）；
- round：纯四舍五入，不到 0.5 股的不买（第 3 版，用户提出）。
这样买到的比例和精确比例有差别。用两步来量化：
1. 按 12-11 的真实价格算股数、实际要花的钱、比例偏差。最新一天的复权价就是真实价，已和基金公司文件、道富官网收盘价核对一致。
   过去的价格是复权价（拆股、分红都调过），不能用来算"买几股"，所以股数只按 12-11 算。
2. 用过去 5 年的历史涨跌，比较"实际比例"和"精确比例"各持有 1 年的收益差。每月第一个交易日开始一次。
   两边用同一份 12-11 成分，只差在比例，所以收益差只反映"取整近似"的影响。成分是今天的，所以绝对收益有后见之明，不看。

数据来源：
- 篮子成分和比例：道富官网持仓文件（SPY、XLK、XLE），research/fund_holdings/raw/2026-12-14/ssga/
- 股价：quant/data/catalog 里 Webull 日线（复权）
- Webull 香港美股收费（官网 webull.hk/pricing，12-14 读取）：佣金 0、平台费 0；卖出收证交会费 0.00206%（最低 0.01 美元）、
  交易活动费每股 0.000195 美元（最低 0.01、最高 9.79）；综合审计追踪费每股 0.000003 美元（买卖都收）。
- 基金年费：道富官网基金列表。
成交价差没有数据，不计入。

用法：quant/.venv/bin/python -I research/cost_compare.py
"""

from __future__ import annotations

import bisect
import json
import statistics
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "quant" / "scripts"))
sys.path.insert(0, str(ROOT / "research"))
from make_index_config import load_closes  # noqa: E402
from summarize_fund_holdings import xlsx_rows  # noqa: E402

RAW = ROOT / "research" / "fund_holdings" / "raw" / "2026-12-14" / "ssga"
TER = {"SPY": 0.000945, "XLK": 0.0008, "XLE": 0.0008}  # 道富官网
NAMES = {"SPY": "标普 500", "XLK": "科技", "XLE": "能源"}
CAPITALS = [10_000, 30_000, 100_000, 300_000, 1_000_000]
SEC, TAF, TAF_MAX, CAT, MIN_FEE = 0.0000206, 0.000195, 9.79, 0.000003, 0.01
TODAY = date(2026, 12, 11)


def basket(fund: str) -> dict[str, float]:
    rows = xlsx_rows(RAW / f"{fund}.xlsx")
    h = next(i for i, r in enumerate(rows) if "Weight" in r and "Ticker" in r)
    ti, wi = rows[h].index("Ticker"), rows[h].index("Weight")
    out = {}
    for r in rows[h + 1:]:
        if not r or not r[0]:
            break
        try:
            w = float(r[wi]) / 100
        except (ValueError, IndexError):
            continue
        t = r[ti].strip()
        if t and t != "-" and w > 0 and not t.startswith("CASH"):
            out[t] = out.get(t, 0) + w
    return out


def series(t: str) -> dict[date, float] | None:
    got = load_closes(t.replace(".", "-")) or load_closes(t)
    if not got or got[0][-1] != TODAY:
        return None
    return dict(zip(got[0], got[1]))


RULES = {
    "min1": lambda target, price: max(1, int(target / price + 0.5)),  # 不到 1 股买 1 股
    "round": lambda target, price: int(target / price + 0.5),  # 不到 0.5 股不买
}
RULE_NAMES = {"min1": "不到 1 股买 1 股", "round": "不到 0.5 股不买"}


def hold_return(w: dict[str, float], px: dict[str, dict], d0: date, d1: date) -> float:
    """按比例 w 在 d0 买入、持有到 d1 的收益。两天都有价格的股票才算，比例重新归一。"""
    ok = {t: v for t, v in w.items() if d0 in px[t] and d1 in px[t]}
    s = sum(ok.values())
    return sum(v / s * px[t][d1] / px[t][d0] for t, v in ok.items()) - 1


def main() -> int:
    cal = sorted(load_closes("SPY")[0])
    starts = []
    for i, d in enumerate(cal):
        if (i == 0 or d.month != cal[i - 1].month) and d + timedelta(days=365) <= cal[-1]:
            starts.append(d)
    def on_or_after(d: date) -> date:
        return cal[bisect.bisect_left(cal, d)]
    windows = [(s, on_or_after(s + timedelta(days=365))) for s in starts]
    full = (cal[0], cal[-1])

    result = {"windows": [(a.isoformat(), b.isoformat()) for a, b in windows], "funds": {}}
    for fund in ("SPY", "XLK", "XLE"):
        raw_w = basket(fund)
        px = {t: series(t) for t in raw_w}
        missing = sorted(t for t, s in px.items() if not s)
        px = {t: s for t, s in px.items() if s}
        tot = sum(raw_w[t] for t in px)
        w = {t: raw_w[t] / tot for t in px}  # 没有股价的按比例分给其他
        p_now = {t: px[t][TODAY] for t in w}
        one_each = sum(p_now.values())
        print(f"\n==== {NAMES[fund]}（{fund} 的成分和比例）：{len(raw_w)} 只，有股价 {len(w)} 只，没有 {missing}；每只买 1 股共 {one_each:,.0f} 美元 ====")
        result["funds"][fund] = {"n": len(raw_w), "priced": len(w), "missing": missing, "one_share_each": one_each, "ter": TER[fund], "rules": {}}
        for rule, shares_rule in RULES.items():
          print(f"  -- 规则：{RULE_NAMES[rule]}")
          rows = []
          for c in CAPITALS:
            n = {t: shares_rule(c * v, p_now[t]) for t, v in w.items()}
            spend = sum(n[t] * p_now[t] for t in w)
            w2 = {t: n[t] * p_now[t] / spend for t in w}
            dev = 0.5 * sum(abs(w2[t] - w[t]) for t in w)
            forced = sum(1 for t, v in w.items() if c * v / p_now[t] < 0.5)  # min1 规则下凑成 1 股的 / round 规则下不买的
            dropped_w = sum(v for t, v in w.items() if n[t] == 0)
            top = sorted(w, key=lambda t: w2[t] - w[t], reverse=True)[:3]
            gaps = [hold_return(w2, px, a, b) - hold_return(w, px, a, b) for a, b in windows]
            r_full_exact, r_full_approx = hold_return(w, px, *full), hold_return(w2, px, *full)
            yrs = (full[1] - full[0]).days / 365.25
            sell_fee = sum(max(MIN_FEE, SEC * n[t] * p_now[t]) + min(TAF_MAX, max(MIN_FEE, TAF * n[t])) + CAT * n[t] for t in w)
            r = {
                "capital": c, "orders": sum(1 for t in w if n[t] > 0), "spend": spend, "below_half_share": forced,
                "dropped_weight": dropped_w, "deviation": dev,
                "most_overweight": [(t, round(w[t], 5), round(w2[t], 5)) for t in top],
                "gap_1y_median_abs": statistics.median(abs(g) for g in gaps), "gap_1y_worst": max(gaps, key=abs),
                "gap_1y_over_1pp": sum(abs(g) > 0.01 for g in gaps), "n_windows": len(gaps),
                "full_exact": r_full_exact, "full_approx": r_full_approx,
                "full_cagr_gap": (1 + r_full_approx) ** (1 / yrs) - (1 + r_full_exact) ** (1 / yrs),
                "sell_all_fee": sell_fee, "fund_fee_year": spend * TER[fund],
            }
            rows.append(r)
            print(f"{c:>9,} 美元 | 实际花 {spend:>10,.0f}（{spend / c - 1:+.0%}）；下单 {r['orders']} 只；不到 0.5 股的 {forced} 只（原比例合计 {dropped_w if rule == 'round' else sum(v for t, v in w.items() if c * v / p_now[t] < 0.5):.1%}）；比例偏差 {dev:.1%}"
                  f" | 1 年收益差：中位 {r['gap_1y_median_abs']:.2%}，最大 {r['gap_1y_worst']:+.2%}，超过 1 个百分点 {r['gap_1y_over_1pp']}/{len(gaps)} 次"
                  f" | 5 年：精确 {r_full_exact:+.1%} 近似 {r_full_approx:+.1%}（每年差 {r['full_cagr_gap']:+.2%}）"
                  f" | 卖光监管费 {sell_fee:.0f}，基金年费 {spend * TER[fund]:,.0f}/年")
            print("      多出来最多的：", ", ".join(f"{t} {a:.2%}→{b:.2%}" for t, a, b in r["most_overweight"]))
          result["funds"][fund]["rules"][rule] = rows
    out = ROOT / "research" / "cost_compare_2026-12-14.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1))
    print(f"\n窗口：{len(windows)} 个，{windows[0][0]} 起到 {windows[-1][0]} 起；5 年：{full[0]} → {full[1]}")
    print("已写：", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
