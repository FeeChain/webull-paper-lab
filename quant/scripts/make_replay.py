"""把历史回测按模拟盘的文件格式写成"回放账本"（paper/replay/），给仪表盘播放。

用法（在 quant/ 目录）：
  .venv/bin/python scripts/make_replay.py                 # 模拟盘里的日线 agent + 候选做法 + 高抛低吸
  .venv/bin/python scripts/make_replay.py --no-candidates

这只是回测结果换个格式：本地历史日线、不联网、没有任何订单。每边 2bp 成本、信号当天收盘价成交（理想执行）。
分钟线只有 180 天，日内 agent 不放进回放。不会覆盖模拟盘账本：只写 meta.json 标明 replay 的目录。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
QUANT_DIR = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(QUANT_DIR))

import backtest_agents as bt  # noqa: E402
from nautilus_trader.persistence import ParquetDataCatalog  # noqa: E402

PAPER_DIR = QUANT_DIR / "paper"
COST_BPS = 2.0


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def build_ledger(rec: Path, start_cash: float) -> dict:
    """由成交记录算出平均成本，现金与持仓取最后一条净值记录。"""
    qty: dict[str, int] = {}
    avg: dict[str, float] = {}
    fees = 0.0
    fills = read_jsonl(rec / "fill.jsonl")
    for f in fills:
        s, q, px = f["symbol"], int(f["qty"]), float(f["price"])
        fees += float(f.get("commission") or 0)
        if f["side"] == "BUY":
            old = qty.get(s, 0)
            avg[s] = (old * avg.get(s, 0.0) + q * px) / (old + q)
            qty[s] = old + q
        else:
            qty[s] = qty.get(s, 0) - q
            if qty[s] <= 0:
                qty.pop(s, None)
                avg.pop(s, None)
    eq = read_jsonl(rec / "equity.jsonl")
    last = eq[-1] if eq else {"cash": start_cash, "ts": 0}
    # 净值记录写在当天下单之前，同一时刻及之后的成交要补进现金；持仓以成交累计为准
    cash = float(last["cash"])
    for f in fills:
        if f["ts"] >= last["ts"]:
            amt = int(f["qty"]) * float(f["price"])
            cash += (amt if f["side"] == "SELL" else -amt) - float(f.get("commission") or 0)
    pos = {s: {"qty": q, "avg_px": round(avg[s], 4)} for s, q in sorted(qty.items()) if q > 0}
    return {"start_cash": start_cash, "cash": round(cash, 2), "positions": pos, "fees": round(fees, 4), "n_fills": len(fills), "replay": True}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", default="replay")
    ap.add_argument("--no-candidates", action="store_true")
    args = ap.parse_args()
    out = PAPER_DIR / args.book
    if args.book == "main" or (out.exists() and not json.loads((out / "meta.json").read_text() if (out / "meta.json").exists() else "{}").get("replay")):
        raise SystemExit(f"{out} 不是回放账本，不覆盖")
    if out.exists():
        shutil.rmtree(out)
    names = [n for n, (_, s) in bt.AGENT_SPECS.items() if s["bar_spec"] == "1-DAY"]
    groups = {}
    if not args.no_candidates:
        for cfg, group in (("agents_candidates.toml", "候选做法"), ("agents_swing.toml", "高抛低吸")):
            for n in bt.load_candidates(QUANT_DIR / cfg):
                names.append(n)
                groups[n] = group
    catalog = ParquetDataCatalog(str(bt.CATALOG_DIR))
    infos, last_px, dates = [], {}, set()
    for n in names:
        cls, spec = bt.AGENT_SPECS[n]
        r = bt.run_agent(n, catalog, COST_BPS, record_dir=str(out / n))
        if "error" in r:
            print(f"{n}: {r['error']}")
            continue
        bars, _ = bt.load_bars(catalog, spec["symbols"], spec["bar_spec"])
        for b in bars:
            last_px[b.bar_type.instrument_id.symbol.value] = b.close.as_double()
        led = build_ledger(out / n, bt.START_CASH)
        (out / "ledgers").mkdir(parents=True, exist_ok=True)
        (out / "ledgers" / f"{n}.json").write_text(json.dumps(led, ensure_ascii=False, indent=1), encoding="utf-8")
        dates.update(d for d, _ in r["daily"])
        infos.append({"agent": n, "label": r["label"], "group": groups.get(n), "strategy": cls.__name__, "bar_spec": spec["bar_spec"]})
        print(f"{r['label']:<16} 收益 {r['daily'][-1][1] / bt.START_CASH - 1:+.1%}  成交 {r['fills']}", flush=True)
    meta = {"replay": True, "start": min(dates), "as_of": max(dates), "cost_bps": COST_BPS,
            "note": "历史回测，不是模拟盘：本地日线、每边 2bp、信号当天收盘价成交", "agents": infos,
            "last_px": {k: round(v, 4) for k, v in last_px.items()}}
    (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"回放账本：{out}（{len(infos)} 个 agent，{meta['start']} → {meta['as_of']}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
