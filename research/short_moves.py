"""几天的涨跌有多大、能不能说明以后、跌了多久能回来（2026-12-15，用户问"一两天/四五天的涨跌是不是无所谓"）。

股价：quant 已有的 Webull 日线（已复权，含分红），不发新的行情请求。
公司：SSGA 12-11 的 SPY 持仓（标普 500 现成员，偏好看：被踢出去的不在里面）。

- 波动分组：按每只股票 5 年里每天涨跌的标准差，把股票平均分成 5 组（看了全段数据，只用来描述，不是交易规则）。
- 每 5 个交易日取一次"这一周"（5 天）涨跌，看之后 3 个月（63 天）、1 年（252 天）的涨跌。
- 同一天内比较：每个日期把股票按这一周涨跌分 5 组，比较各组之后的涨跌中位数，再对所有日期取平均。
  这样大盘整体涨跌的影响被抵消，只看"这一周跌得多的股票之后是不是更差"。
- 大跌一周：每只股票自己最差的 5% 的周。看之后 3 个月、1 年内有没有涨回大跌前的价格。

用法：quant/.venv/bin/python -I research/short_moves.py
"""

import json
import statistics as st
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "quant" / "scripts"))
sys.path.insert(0, str(ROOT / "research"))
from make_index_config import load_closes  # noqa: E402
import cost_compare as cc  # noqa: E402

OUT = ROOT / "research" / "short_moves_2026-12-15.json"
STEP, H3, H12 = 5, 63, 252


def closes(t: str):
    g = load_closes(t.replace(".", "-")) or load_closes(t)
    return list(g[1]) if g and len(g[0]) > 600 else None


def q(xs, p):
    return st.quantiles(xs, n=100)[p - 1]


def main() -> int:
    data = {}
    for t in cc.basket("SPY"):
        c = closes(t)
        if c:
            data[t] = c
    n_days = max(len(c) for c in data.values())
    data = {t: c for t, c in data.items() if len(c) == n_days}  # 5 年都在交易的，日期对齐
    vol = {t: st.pstdev([c[i] / c[i - 1] - 1 for i in range(1, len(c))]) for t, c in data.items()}
    order = sorted(vol, key=vol.get)
    group = {t: i * 5 // len(order) for i, t in enumerate(order)}
    res = {"n_stocks": len(data), "n_days": n_days, "groups": [], "predict": {}, "references": {}}

    for gi in range(5):
        ts = [t for t in data if group[t] == gi]
        d1, w5, rec3, rec12, up12, base12 = [], [], [], [], [], []
        for t in ts:
            c = data[t]
            base12 += [c[i + H12] >= c[i - STEP] for i in range(STEP, len(c) - H12, STEP)]  # 对照：任意一周
            d1 += [abs(c[i] / c[i - 1] - 1) for i in range(1, len(c))]
            weeks = [(i, c[i] / c[i - STEP] - 1) for i in range(STEP, len(c), STEP)]
            w5 += [abs(r) for _, r in weeks]
            cut = q([r for _, r in weeks], 5)
            for i, r in weeks:
                if r <= cut and i + H12 < len(c):
                    before = c[i - STEP]
                    rec3.append(max(c[i + 1:i + 1 + H3]) >= before)
                    rec12.append(max(c[i + 1:i + 1 + H12]) >= before)
                    up12.append(c[i + H12] >= before)
        worst = [q([c[i] / c[i - STEP] - 1 for i in range(STEP, len(c), STEP)], 5) for c in (data[t] for t in ts)]
        res["groups"].append({
            "group": gi + 1, "n": len(ts), "examples": [t for t in ts if t in ("NVDA", "AMD", "TSLA", "MU", "AVGO", "AAPL", "MSFT", "JPM", "KO", "PG", "JNJ", "WMT", "XOM", "LLY", "ORCL", "INTC")][:6],
            "annual_vol_med": st.median(vol[t] for t in ts) * 252 ** 0.5,
            "day_abs_med": st.median(d1), "week_abs_med": st.median(w5), "worst5pct_week_med": st.median(worst),
            "n_big_drop_weeks": len(rec3), "recover_3m": sum(rec3) / len(rec3), "recover_1y": sum(rec12) / len(rec12),
            "above_after_1y": sum(up12) / len(up12), "above_after_1y_any_week": sum(base12) / len(base12),
        })

    for h, name in ((H3, "3m"), (H12, "1y")):
        per_q = [[] for _ in range(5)]
        for i in range(STEP, n_days - h, STEP):
            rows = sorted((data[t][i] / data[t][i - STEP] - 1, data[t][i + h] / data[t][i] - 1) for t in data)
            k = len(rows)
            for g in range(5):
                per_q[g].append(st.median(f for _, f in rows[g * k // 5:(g + 1) * k // 5]))
        res["predict"][name] = {"n_dates": len(per_q[0]), "future_med_by_week_quintile": [st.mean(x) for x in per_q]}

    for t in ("SPY", "ANT"):
        g = load_closes(t)
        if g:
            c = list(g[1])
            r = [c[i] / c[i - 1] - 1 for i in range(1, len(c))]
            wk = [abs(c[i] / c[i - STEP] - 1) for i in range(STEP, len(c), STEP)]
            res["references"][t] = {"days": len(c), "annual_vol": st.pstdev(r) * 252 ** 0.5, "day_abs_med": st.median(abs(x) for x in r),
                                    "week_abs_med": st.median(wk)}
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=1))

    print(f"{res['n_stocks']} 只标普 500 现成员，{n_days} 个交易日")
    print("组  年化波动  一天涨跌(中位)  一周涨跌(中位)  最差5%的一周  大跌周数  3个月内涨回  1年内涨回  1年后高于跌前（任意一周）  例子")
    for g in res["groups"]:
        print(f"{g['group']}   {g['annual_vol_med']:6.0%}     ±{g['day_abs_med']:.1%}        ±{g['week_abs_med']:.1%}        {g['worst5pct_week_med']:+.1%}      "
              f"{g['n_big_drop_weeks']:5}    {g['recover_3m']:5.0%}      {g['recover_1y']:5.0%}      {g['above_after_1y']:5.0%}（{g['above_after_1y_any_week']:.0%}）     {','.join(g['examples'])}")
    for t, r in res["references"].items():
        print(f"{t}：{r['days']} 天，年化波动 {r['annual_vol']:.0%}，一天 ±{r['day_abs_med']:.1%}，一周 ±{r['week_abs_med']:.1%}")
    for name, p in res["predict"].items():
        print(f"按这一周涨跌分 5 组，之后 {name} 涨跌中位（{p['n_dates']} 个日期平均，从跌最多到涨最多）：",
              "  ".join(f"{x:+.1%}" for x in p["future_med_by_week_quintile"]))
    print(f"结果 → {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
