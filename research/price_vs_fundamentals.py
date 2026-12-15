"""公司业绩涨跌和股价涨跌有多大关系（2026-12-14，用户问"股票跟实际工程结果不一样"）。

业绩：SEC 公开财报（fetch_sec_fundamentals.py 下载，当作不可信数据，用 python -I 解析）。
股价：quant 里已有的 Webull 日线（已复权，含分红），不发新的行情请求。
公司：SSGA 12-11 的 SPY 持仓（标普 500 现成员），同一家公司的两个代码只算一次。

做法：
- 每家公司按它自己的财年结束日对齐股价：财年 a 结束那天 → 财年 b 结束那天的股价涨跌，
  对比同一段时间净利润（NetIncomeLoss）和营收的变化。这是"事后知道业绩"的同期关系。
- 1 年窗口：2021→2022、2022→2023、2023→2024、2024→2025；多年窗口：3 年 2022→2025、4 年 2021→2025。
  股价从 2021-12-20 才有，财年在那之前结束的公司（苹果、微软等 65 家）进不了 2021 起点的窗口，
  所以多年结论以 3 年窗口为主（全部公司都能进），4 年窗口作对照。
- 不用每股盈利（EPS）：SEC 的旧年份数字可能没按后来的拆股调整（例如 NVDA 2024 年 1 拆 10），会算错。
  净利润是公司整体数字，不受拆股影响，但没反映回购，这一点在报告里说明。
- 增长率只在起点为正时计算（起点亏损时百分比没有意义）。
已知偏差：只用现在还在标普 500 的公司（被踢出去的不在里面）。

用法：quant/.venv/bin/python -I research/price_vs_fundamentals.py [原始数据目录]
"""

import json
import statistics as st
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "quant" / "scripts"))
sys.path.insert(0, str(ROOT / "research"))
from make_index_config import load_closes  # noqa: E402
import cost_compare as cc  # noqa: E402

RAW = Path(sys.argv[1]) if len(sys.argv) > 1 else sorted((ROOT / "research" / "sec_fundamentals" / "raw").iterdir())[-1]
OUT = ROOT / "research" / "price_vs_fundamentals_2026-12-15.json"
REV = ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
       "RevenueFromContractWithCustomerIncludingAssessedTax", "RevenuesNetOfInterestExpense"]
PAIRS_1Y = [(2021, 2022), (2022, 2023), (2023, 2024), (2024, 2025)]
PAIR_3Y = (2022, 2025)
PAIR_4Y = (2021, 2025)


def frame(concept: str, unit: str, y: int) -> dict[int, tuple[date, float]]:
    p = RAW / f"frame_{concept}_{unit}_CY{y}.json"
    if not p.exists():
        return {}
    return {int(r["cik"]): (date.fromisoformat(r["end"]), float(r["val"])) for r in json.loads(p.read_text()).get("data", [])}


def ranks(xs: list[float]) -> list[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    r = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            r[order[k]] = (i + j) / 2
        i = j + 1
    return r


def pearson(x: list[float], y: list[float]) -> float:
    mx, my = st.mean(x), st.mean(y)
    sxy = sum((a - mx) * (b - my) for a, b in zip(x, y))
    return sxy / (sum((a - mx) ** 2 for a in x) * sum((b - my) ** 2 for b in y)) ** 0.5


def spearman(x: list[float], y: list[float]) -> float:
    return pearson(ranks(x), ranks(y))


def price_series(t: str):
    g = load_closes(t.replace(".", "-")) or load_closes(t)
    return (g[0], g[1]) if g else None


def px_on(series, d: date) -> float | None:
    days, closes = series
    if d < days[0]:
        return None
    lo, hi = 0, len(days) - 1
    while lo < hi:  # 最后一个 ≤ d 的交易日
        mid = (lo + hi + 1) // 2
        if days[mid] <= d:
            lo = mid
        else:
            hi = mid - 1
    return closes[lo]


def build_rows() -> tuple[list[dict], dict]:
    tick = {v["ticker"].upper(): int(v["cik_str"]) for v in json.loads((RAW / "company_tickers.json").read_text()).values()}
    years = sorted({y for p in PAIRS_1Y + [PAIR_3Y, PAIR_4Y] for y in p})
    ni = {y: frame("NetIncomeLoss", "USD", y) for y in years}
    rev = {c: {y: frame(c, "USD", y) for y in years} for c in REV}
    seen, rows, info = set(), [], {"basket": 0, "no_cik": [], "no_price": [], "dup": []}
    for t in cc.basket("SPY"):
        info["basket"] += 1
        cik = tick.get(t.replace(".", "-").upper())
        if cik is None:
            info["no_cik"].append(t)
            continue
        if cik in seen:
            info["dup"].append(t)
            continue
        seen.add(cik)
        ps = price_series(t)
        if not ps:
            info["no_price"].append(t)
            continue
        for a, b in PAIRS_1Y + [PAIR_3Y, PAIR_4Y]:
            if cik not in ni[a] or cik not in ni[b]:
                continue
            (ea, na), (eb, nb) = ni[a][cik], ni[b][cik]
            if not 300 <= (eb - ea).days / (b - a) <= 430:
                continue
            pa, pb = px_on(ps, ea), px_on(ps, eb)
            if not pa or not pb:
                continue
            ra = rb = None
            for c in REV:  # 两年用同一个营收名字
                if cik in rev[c][a] and cik in rev[c][b]:
                    ra, rb = rev[c][a][cik][1], rev[c][b][cik][1]
                    break
            rows.append({"t": t, "a": a, "b": b, "end_a": str(ea), "end_b": str(eb), "ni_a": na, "ni_b": nb,
                         "rev_a": ra, "rev_b": rb, "price": pb / pa - 1})
    return rows, info


def summarize(rows: list[dict], kind: str) -> dict:
    a_key, b_key = ("ni_a", "ni_b") if kind == "ni" else ("rev_a", "rev_b")
    ok = [r for r in rows if r[a_key] and r[a_key] > 0 and r[b_key] is not None]
    g = [r[b_key] / r[a_key] - 1 for r in ok]
    p = [r["price"] for r in ok]
    n = len(ok)
    if n < 25:
        return {"n": n}
    order = sorted(range(n), key=lambda i: g[i])
    quint = []
    for q in range(5):
        idx = order[q * n // 5:(q + 1) * n // 5]
        quint.append({"n": len(idx), "growth_med": st.median(g[i] for i in idx), "price_med": st.median(p[i] for i in idx),
                      "price_up": sum(p[i] > 0 for i in idx) / len(idx)})
    up_g = [p[i] > 0 for i in range(n) if g[i] > 0]
    agree = sum((g[i] > 0) == (p[i] > 0) for i in range(n)) / n
    pu, gu = sum(x > 0 for x in p) / n, sum(x > 0 for x in g) / n
    big_up = [i for i in range(n) if g[i] > 0.2]
    big_dn = [i for i in range(n) if g[i] < -0.2]
    return {
        "n": n, "spearman": spearman(g, p), "quintiles": quint,
        "direction_agree": agree, "agree_if_unrelated": pu * gu + (1 - pu) * (1 - gu),
        "growth_up_share": gu, "price_up_share": pu, "price_up_when_growth_up": sum(up_g) / len(up_g) if up_g else None,
        "big_growth_but_price_down": sum(p[i] < 0 for i in big_up) / len(big_up) if big_up else None, "n_big_up": len(big_up),
        "big_drop_but_price_up": sum(p[i] > 0 for i in big_dn) / len(big_dn) if big_dn else None, "n_big_dn": len(big_dn),
    }


def asml() -> dict:
    p = next(RAW.glob("companyfacts_ASML_*.json"), None)
    if not p:
        return {}
    allf = json.loads(p.read_text()).get("facts", {})
    facts = {**allf.get("us-gaap", {}), **allf.get("ifrs-full", {})}  # ASML 的 XBRL 用的是美国会计准则的标签，金额是欧元

    def annual(tag: str) -> dict[int, float]:
        out = {}
        for unit, recs in facts.get(tag, {}).get("units", {}).items():
            if unit != "EUR":
                continue
            for r in sorted(recs, key=lambda r: r.get("filed", "")):  # 后申报的覆盖先申报的
                if "start" not in r:
                    continue
                s, e = date.fromisoformat(r["start"]), date.fromisoformat(r["end"])
                if 350 <= (e - s).days <= 380 and 2020 <= e.year <= 2026:
                    out[e.year] = float(r["val"])
        return out

    rev = annual("Revenue") or annual("RevenueFromContractWithCustomerExcludingAssessedTax") or annual("SalesRevenueGoodsNet")
    prof = annual("ProfitLossAttributableToOwnersOfParent") or annual("NetIncomeLoss") or annual("ProfitLoss")
    ps = price_series("ASML")
    years = sorted(set(rev) | set(prof))
    tab = [{"year": y, "revenue_eur": rev.get(y), "profit_eur": prof.get(y), "price_usd_yearend": px_on(ps, date(y, 12, 31)) if ps else None}
           for y in years]
    return {"rows": tab, "price_now": ps[1][-1] if ps else None, "price_now_date": str(ps[0][-1]) if ps else None}


def main() -> int:
    rows, info = build_rows()
    res = {"raw": str(RAW), "info": {k: v if isinstance(v, int) else v[:30] for k, v in info.items()}, "n_rows": len(rows)}
    one = [r for r in rows if r["b"] - r["a"] == 1]
    three = [r for r in rows if (r["a"], r["b"]) == PAIR_3Y]
    four = [r for r in rows if (r["a"], r["b"]) == PAIR_4Y]
    for kind in ("ni", "rev"):
        res[f"{kind}_1y_pooled"] = summarize(one, kind)
        res[f"{kind}_1y_by_year"] = {f"{a}->{b}": summarize([r for r in one if r["a"] == a], kind) for a, b in PAIRS_1Y}
        res[f"{kind}_3y"] = summarize(three, kind)
        res[f"{kind}_4y"] = summarize(four, kind)
    res["asml"] = asml()
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=1))

    print(f"原始数据 {RAW.name}；SPY 持仓 {info['basket']} 个代码，找不到 SEC 编号 {len(info['no_cik'])}，重复公司 {len(info['dup'])}，没股价 {len(info['no_price'])}")
    for kind, name in (("ni", "净利润"), ("rev", "营收")):
        for label, key in (("1 年（4 个年度合并）", f"{kind}_1y_pooled"), ("3 年（2022→2025）", f"{kind}_3y"), ("4 年（2021→2025）", f"{kind}_4y")):
            s = res[key]
            if s["n"] < 25:
                print(f"{name} {label}：样本太少 {s['n']}")
                continue
            print(f"\n{name} {label}：{s['n']} 个样本，排名相关 {s['spearman']:+.2f}；"
                  f"方向一致 {s['direction_agree']:.0%}（假如毫无关系约 {s['agree_if_unrelated']:.0%}）")
            print(f"  {name}涨 >20% 但股价跌：{s['big_growth_but_price_down']:.0%}（{s['n_big_up']} 个）；"
                  f"{name}跌 >20% 但股价涨：{(s['big_drop_but_price_up'] or 0):.0%}（{s['n_big_dn']} 个）")
            for i, q in enumerate(s["quintiles"], 1):
                print(f"  第 {i} 组（{name}变化中位 {q['growth_med']:+.0%}）：股价中位 {q['price_med']:+.0%}，股价上涨的占 {q['price_up']:.0%}")
        print(f"  {name}每年分开的排名相关：" + "，".join(f"{k} {v['spearman']:+.2f}" for k, v in res[f"{kind}_1y_by_year"].items() if v["n"] >= 25))
    a = res["asml"]
    if a:
        print("\nASML（营收、归属股东利润：欧元；股价：美元，年底收盘）")
        for r in a["rows"]:
            f = lambda x, d=1e9: f"{x / d:6.2f}" if x else "     -"
            print(f"  {r['year']}  营收 {f(r['revenue_eur'])} 十亿  利润 {f(r['profit_eur'])} 十亿  股价 {f(r['price_usd_yearend'], 1)}")
        print(f"  最新股价 {a['price_now']:.2f}（{a['price_now_date']}）")
    print(f"\n结果 → {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
