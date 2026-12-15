"""用指数成分股名单生成回测配置 agents_index.toml（只回测，不进模拟盘）。

做法：标普 1500（500 大盘 + 400 中盘 + 600 小盘）按 GICS 11 个行业分组，每组跑和模拟盘一样的 5 种做法
（等权持有、趋势跟随、动量轮动、波动率管理、逆波动加权），策略和参数直接从 agents.toml / agents_candidates.toml
里的 AI 组复制，只换股票池。另加全部股票的等权、低波动选股，以及大/中/小盘各自等权。

只用 5 年日线完整的股票：起点晚于 FULL_START（期间上市或分拆）、停牌缺很多天、
或出现像没复权的拆股、分拆造成的价格断层（单日涨跌超过 42% 但成交量没放大）的股票都剔掉，剔除名单写进 data/index_universe_<日期>.json。

用法：
  .venv/bin/python scripts/make_index_config.py data/index_members_2026-12-12.tsv
  # 只用 2021 年底已在标普 500 的股票（检验"用今天的成分股回测"带来的后见之明）：
  .venv/bin/python scripts/make_index_config.py data/index_members_sp500-2021_2026-12-12.tsv \
      --out agents_index_sp500-2021.toml --prefix so --title "2021 年底的标普 500"
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import tomllib
from datetime import date
from pathlib import Path

import pyarrow.parquet as pq

QUANT_DIR = Path(__file__).resolve().parents[1]
BARS_DIR = QUANT_DIR / "data" / "catalog" / "data" / "bars"
FULL_START = date(2021, 12, 31)  # 日线从 2021-12-20 起；这天之后才有数据的算"期间上市"

SECTORS = {  # GICS 行业 -> (代码, 中文名)
    "Information Technology": ("tech", "信息技术"),
    "Communication Services": ("comm", "通信服务"),
    "Consumer Discretionary": ("discr", "可选消费"),
    "Consumer Staples": ("staples", "必需消费"),
    "Health Care": ("health", "医疗"),
    "Financials": ("fin", "金融"),
    "Energy": ("energy", "能源"),
    "Industrials": ("indust", "工业"),
    "Materials": ("mater", "材料"),
    "Real Estate": ("realty", "房地产"),
    "Utilities": ("util", "公用事业"),
}
TIERS = {"SP500": ("large", "大盘 500"), "SP400": ("mid", "中盘 400"), "SP600": ("small", "小盘 600")}
# 每个行业跑的做法：(后缀, 中文, 模板配置文件, 模板 agent)
METHODS = [
    ("ew", "等权持有", "agents.toml", "bench_ai_ew"),
    ("trend", "趋势跟随", "agents.toml", "trend_ai"),
    ("mom", "动量轮动", "agents.toml", "momentum_ai"),
    ("volmgd", "波动率管理", "agents_candidates.toml", "volmgd_ai"),
    ("invvol", "逆波动加权", "agents_candidates.toml", "invvol_ai"),
]


def load_closes(sym: str) -> tuple[list[date], list[float], list[float]] | None:
    d = BARS_DIR / f"{sym}.WEBULL-1-DAY-LAST-EXTERNAL"
    files = sorted(d.glob("*.parquet")) if d.exists() else []
    if not files:
        return None
    t = pq.read_table(files[-1], columns=["close", "volume", "ts_event"])
    days = [ts.date() for ts in t.column("ts_event").to_pylist()]
    closes = [float(x) for x in t.column("close").to_pylist()]
    volumes = [float(x) for x in t.column("volume").to_pylist()]
    return days, closes, volumes


def split_like(days: list[date], closes: list[float], volumes: list[float]) -> str | None:
    """单日涨跌超过 42%（|ln| > 0.35）但成交量不到前 20 天平均的 3 倍：像没复权的拆股或分拆造成的断层。
    真实的财报暴涨暴跌成交量会放大好几倍（2026-12-12 检查：64 只大幅跳变里 62 只放量 4–70 倍，
    只有 AAON 2023-08 的 3 拆 2 和 CXT 2023-04 的分拆没放量）。"""
    for i in range(1, len(closes)):
        a, b = closes[i - 1], closes[i]
        if a <= 0 or b <= 0:
            return "价格非正"
        if abs(math.log(b / a)) <= 0.35:
            continue
        prev = volumes[max(0, i - 21) : i - 1]
        avg = sum(prev) / len(prev) if prev else 0
        if avg and volumes[i] < 3 * avg:
            return f"{days[i]} 单日 ×{b / a:.3f}，成交量只有平时 {volumes[i] / avg:.1f} 倍"
    return None


def template(file: str, agent: str) -> dict:
    data = tomllib.loads((QUANT_DIR / file).read_text(encoding="utf-8"))
    return data["agents"][agent]


def toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, list):
        return "[" + ", ".join(toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{k} = {toml_value(x)}" for k, x in v.items()) + " }"
    raise TypeError(type(v))


def agent_block(name: str, label: str, tpl: dict, symbols: list[str]) -> str:
    extra = [s for s in tpl["symbols"] if not s.startswith("@")]  # 如动量的 SPY（只判断大盘）
    lines = [f"[agents.{name}]", f"label = {toml_value(label)}", f"strategy = {toml_value(tpl['strategy'])}"]
    lines.append(f"symbols = {toml_value(symbols + [s for s in extra if s not in symbols])}")
    for key in ("bar_spec", "warmup", "alloc", "rebalance_band"):
        if key in tpl:
            lines.append(f"{key} = {toml_value(tpl[key])}")
    if tpl.get("params"):
        lines.append(f"params = {toml_value(tpl['params'])}")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("members", type=Path, help="成分股名单（制表符分隔：symbol name sector index）")
    ap.add_argument("--out", type=Path, default=QUANT_DIR / "agents_index.toml")
    ap.add_argument("--prefix", default="sp", help="agent 名前缀")
    ap.add_argument("--title", default="标普1500", help="中文名里全部股票那一组的叫法")
    args = ap.parse_args()
    members = [ln.split("\t")[:4] for ln in args.members.read_text(encoding="utf-8").splitlines()[1:] if ln.strip()]
    stamp = args.members.stem.removeprefix("index_members_")

    loaded = {m[0]: load_closes(m[0]) for m in members}
    last_day = max(v[0][-1] for v in loaded.values() if v)
    max_n = max(len(v[0]) for v in loaded.values() if v)
    kept: list[list[str]] = []
    dropped: dict[str, dict[str, str]] = {"no_data": {}, "short": {}, "gaps": {}, "split_like": {}}
    for sym, name, sector, index in members:
        v = loaded[sym]
        if v is None:
            dropped["no_data"][sym] = name
        elif v[0][0] > FULL_START or v[0][-1] < last_day:
            dropped["short"][sym] = f"{name}（{v[0][0]} → {v[0][-1]}）"
        elif len(v[0]) < 0.98 * max_n:
            dropped["gaps"][sym] = f"{name}（{len(v[0])} 根）"
        elif why := split_like(*v):
            dropped["split_like"][sym] = f"{name}（{why}）"
        else:
            kept.append([sym, name, sector, index])

    by_sector: dict[str, list[str]] = {}
    by_tier: dict[str, list[str]] = {}
    for sym, _, sector, index in kept:
        by_sector.setdefault(sector, []).append(sym)
        by_tier.setdefault(index, []).append(sym)

    blocks = [
        "# 自动生成：scripts/make_index_config.py（" + args.members.name + "）。只用于回测，不进模拟盘。\n"
        "# 标普 1500 按 GICS 行业分组；策略与参数复制自 agents.toml / agents_candidates.toml 的 AI 组，只换股票池。\n"
        f"# 用了 {len(kept)} 只 5 年日线完整的股票；剔除名单见 data/index_universe_{stamp}.json。\n"
        "# 注意：名单是今天的成分股，过去几年被剔除、被收购、退市的公司不在里面（幸存者偏差）。\n"
    ]
    for sector, (code, cn) in SECTORS.items():
        syms = by_sector.get(sector, [])
        if not syms:
            continue
        for suffix, mcn, file, tpl_name in METHODS:
            blocks.append(agent_block(f"{args.prefix}_{code}_{suffix}", f"{cn}·{mcn}", template(file, tpl_name), syms))
    all_syms = [k[0] for k in kept]
    blocks.append(agent_block(f"{args.prefix}_all_ew", f"{args.title}·等权持有", template("agents_candidates.toml", "bench_all_ew"), all_syms))
    blocks.append(agent_block(f"{args.prefix}_all_lowvol", f"{args.title}·低波动选股", template("agents_candidates.toml", "lowvol_all"), all_syms))
    for index, (code, cn) in TIERS.items():
        if index not in by_tier or len(by_tier) < 2:
            continue  # 名单只有一档时不另加分档等权
        blocks.append(agent_block(f"{args.prefix}_{code}_ew", f"{cn}·等权持有", template("agents.toml", "bench_ai_ew"), by_tier.get(index, [])))
    args.out.write_text("\n".join(blocks), encoding="utf-8")

    summary = {
        "members_file": args.members.name,
        "members": len(members),
        "kept": len(kept),
        "last_day": str(last_day),
        "kept_by_sector": {SECTORS[s][1]: len(v) for s, v in by_sector.items()},
        "kept_by_tier": {TIERS[t][1]: len(v) for t, v in by_tier.items()},
        "dropped": dropped,
    }
    (QUANT_DIR / "data" / f"index_universe_{stamp}.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"名单 {len(members)} 只，用 {len(kept)} 只；剔除：" + "，".join(f"{k} {len(v)}" for k, v in dropped.items()))
    print("各行业：" + "，".join(f"{SECTORS[s][1]} {len(v)}" for s, v in by_sector.items()))
    print(f"已写：{args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
