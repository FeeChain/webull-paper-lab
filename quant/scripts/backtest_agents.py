"""所有策略 agent 的回测与排行榜。每个 agent 单独一个回测引擎、一个 10 万美元虚拟账户。

用法：
  .venv/bin/python scripts/backtest_agents.py                    # 全部 agent
  .venv/bin/python scripts/backtest_agents.py --agents momentum_ai bench_smh
  .venv/bin/python scripts/backtest_agents.py --cost-bps 5       # 成本压力测试
  .venv/bin/python scripts/backtest_agents.py --lag 1            # 信号晚一根 K 线执行（检验对成交时点的依赖）

两张表：
  A. 日线 agent 的完整区间（约 5 年）。
  B. 所有 agent 的共同区间（分钟线只有约 180 天，所以是最近约 6 个月），日线 agent 的净值在区间起点重新起算。

成交假设：K 线收盘后下市价单，按该 K 线收盘价成交；每边成本按成交金额 --cost-bps 个基点（默认 2）；
只做多、不加杠杆、整数股。注意：股票池是今天挑的（AI/半导体），回测存在选股的后见之明。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nautilus_trader.backtest import BacktestEngine  # noqa: E402
from nautilus_trader.common import LoggerConfig, LogLevel  # noqa: E402
from nautilus_trader.config import BacktestEngineConfig  # noqa: E402
from nautilus_trader.data import DataEngineConfig  # noqa: E402
from nautilus_trader.execution import MakerTakerFeeModel  # noqa: E402
from nautilus_trader.model import AccountType, Currency, Money, OmsType, TraderId  # noqa: E402
from nautilus_trader.persistence import ParquetDataCatalog  # noqa: E402

from wbquant.adapter.bars import make_equity  # noqa: E402
from wbquant.adapter.data import VENUE  # noqa: E402
from wbquant.metrics import summarize_daily, to_daily, window  # noqa: E402
from wbquant.risk import risk_engine_config  # noqa: E402
from wbquant.strategies.agents import AGENT_NAMES_CN, AGENT_SPECS, make_agent  # noqa: E402
from wbquant.strategies.portfolio import source_bar_type  # noqa: E402

QUANT_DIR = Path(__file__).resolve().parents[1]
CATALOG_DIR = QUANT_DIR / "data" / "catalog"
REPORT_DIR = QUANT_DIR / "reports"
START_CASH = 100_000
USD = Currency.from_str("USD")


def load_bars(catalog: ParquetDataCatalog, symbols: list[str], spec: str) -> tuple[list, list[str]]:
    bars, missing = [], []
    for sym in symbols:
        b = catalog.query_bars(identifiers=[str(source_bar_type(sym, spec))])
        if not b:
            missing.append(sym)
        bars.extend(b)
    bars.sort(key=lambda x: x.ts_event)
    return bars, missing


def run_agent(name: str, catalog: ParquetDataCatalog, cost_bps: float, lag: int = 0, record_dir: str | None = None, cash: float = START_CASH) -> dict:
    cls, spec = AGENT_SPECS[name]
    bars, missing = load_bars(catalog, spec["symbols"], spec["bar_spec"])
    if not bars:
        return {"name": name, "error": "no data"}
    rate = Decimal(str(cost_bps)) / Decimal(10_000)
    engine = BacktestEngine(
        BacktestEngineConfig(
            trader_id=TraderId.from_str("BACKTEST-001"),
            logging=LoggerConfig(stdout_level=LogLevel.ERROR),
            data_engine=DataEngineConfig(time_bars_build_with_no_updates=False),
            risk_engine=risk_engine_config(),  # 不限每秒下单笔数（默认 100 笔，股票多的组合一次调仓会超过）
        )
    )
    engine.add_venue(
        venue=VENUE,
        oms_type=OmsType.NETTING,
        account_type=AccountType.CASH,
        base_currency=USD,
        starting_balances=[Money(cash, USD)],
        fee_model=MakerTakerFeeModel(maker_rate=rate, taker_rate=rate),
        bar_execution=True,
    )
    for sym in spec["symbols"]:
        engine.add_instrument(make_equity(sym))
    engine.add_data(bars)
    agent = make_agent(name, record_dir=record_dir, overrides={"exec_lag": lag} if lag else None)  # record_dir：回放用，按模拟盘格式写记录
    engine.add_strategy(agent)
    t0 = time.time()
    engine.run()
    fills = engine.generate_order_fills_report()
    n_fills = 0 if fills is None else len(fills)
    daily = to_daily(agent.equity_curve)
    engine.dispose()
    return {
        "name": name,
        "label": AGENT_NAMES_CN.get(name, name),
        "bar_spec": spec["bar_spec"],
        "symbols": spec["symbols"],
        "missing_data": missing,
        "fills": n_fills,
        "rejected": agent.n_rejected,
        "skipped": agent.n_skipped,
        "start_cash": cash,
        "seconds": round(time.time() - t0, 1),
        "daily": [(d.isoformat(), round(v, 2)) for d, v in daily],
        "full": summarize_daily(daily, start_value=cash),
    }


def fmt_row(label: str, s: dict, fills: int | str) -> str:
    if not s:
        return f"{label:<14}  （数据不足）"
    return (
        f"{label:<14}{s['total_return']:>9.1%}{s['cagr']:>9.1%}{s['max_drawdown']:>9.1%}"
        f"{s['sharpe']:>7.2f}{s['volatility']:>8.1%}{fills:>8}"
    )


HEADER = f"{'agent':<14}{'总收益':>8}{'年化':>8}{'最大回撤':>8}{'夏普':>6}{'波动率':>7}{'成交':>6}"


def load_candidates(path: Path) -> list[str]:
    """读入候选策略配置（只在本进程里登记，不影响模拟盘），返回其中的 agent 名。"""
    from wbquant.strategies import agents as agents_mod  # noqa: PLC0415
    from wbquant.strategies.candidates import STRATEGIES as CANDIDATES  # noqa: PLC0415

    agents_mod.STRATEGIES.update(CANDIDATES)
    specs, labels = agents_mod.load_agent_specs(path)
    clash = set(specs) & set(AGENT_SPECS)
    if clash:
        raise SystemExit(f"候选配置里的名字和 agents.toml 重复：{sorted(clash)}")
    AGENT_SPECS.update(specs)
    AGENT_NAMES_CN.update(labels)
    return list(specs)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--agents", nargs="*", default=None, help="要跑的 agent（默认：agents.toml 全部；给了 --config 时为候选配置全部）")
    ap.add_argument("--config", type=Path, default=None, help="另外加载的候选策略配置，如 agents_candidates.toml")
    ap.add_argument("--since", type=date.fromisoformat, default=None, help="另算一个从这天开始的共同区间（日线 agent）")
    ap.add_argument("--cost-bps", type=float, default=2.0)
    ap.add_argument("--lag", type=int, default=0, help="信号延后几根 K 线执行（基准和等权持有不受影响）")
    ap.add_argument("--cash", type=float, default=START_CASH, help="起始资金（股票多时用大一点，免得整数股买不起、钱闲着）")
    ap.add_argument("--out", type=Path, default=None, help="结果 JSON 存到哪（默认 reports/agents_backtest_<时间>.json）")
    args = ap.parse_args()
    extra = load_candidates(args.config if args.config.is_absolute() else QUANT_DIR / args.config) if args.config else []
    if args.agents is None:
        args.agents = extra or list(AGENT_SPECS)

    catalog = ParquetDataCatalog(str(CATALOG_DIR))
    results = []
    for name in args.agents:
        hold = name.startswith("bench") or AGENT_SPECS[name][0].__name__ == "BuyAndHold"
        r = run_agent(name, catalog, args.cost_bps, 0 if hold else args.lag, cash=args.cash)
        results.append(r)
        note = f"  缺数据：{r['missing_data']}" if r.get("missing_data") else ""
        print(f"跑完 {name:<12} {r.get('seconds', 0):>6}s  成交 {r.get('fills', 0)} 笔{note}", flush=True)

    # 共同区间：所有 5 分钟 agent 都有数据的日期范围
    intraday = [r for r in results if r.get("bar_spec") == "5-MINUTE" and r.get("daily")]
    common_start = max((date.fromisoformat(r["daily"][0][0]) for r in intraday), default=None)

    lag_note = f"，信号延后 {args.lag} 根 K 线执行" if args.lag else ""
    print(f"\n每边成本 {args.cost_bps} bp{lag_note}，起始资金 ${args.cash:,.0f}；股票池为今天所选，存在后见之明\n")
    print("A. 日线 agent，完整区间")
    print(HEADER)
    for r in results:
        if r.get("bar_spec") == "1-DAY" and r.get("full"):
            print(fmt_row(r["label"], r["full"], r["fills"]) + f"   {r['full']['start']}→{r['full']['end']}")

    if args.since:
        print(f"\nC. 日线 agent，{args.since} 起（所有 agent 指标都已攒够历史；在起点重新起算）")
        print(HEADER)
        for r in results:
            if r.get("bar_spec") != "1-DAY" or not r.get("daily"):
                continue
            d = [(date.fromisoformat(x), v) for x, v in r["daily"]]
            r["since"] = summarize_daily(window(d, start=args.since), start_value=None)
            print(fmt_row(r["label"], r["since"], r["fills"]))

    if common_start:
        print(f"\nB. 所有 agent，共同区间 {common_start} 起（日线 agent 在区间起点重新起算；成交数为全区间）")
        print(HEADER)
        rows = []
        for r in results:
            if not r.get("daily"):
                continue
            d = [(date.fromisoformat(x), v) for x, v in r["daily"]]
            w = window(d, start=common_start)
            s = summarize_daily(w, start_value=args.cash if r["bar_spec"] == "5-MINUTE" else None)
            r["common"] = s
            rows.append((s.get("total_return", float("-inf")), r, s))
        for _, r, s in sorted(rows, key=lambda x: -x[0]):
            print(fmt_row(r["label"], s, r["fills"]))

    REPORT_DIR.mkdir(exist_ok=True)
    out = args.out or REPORT_DIR / f"agents_backtest_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    out.write_text(
        json.dumps({"cost_bps": args.cost_bps, "lag": args.lag, "start_cash": args.cash, "config": str(args.config or ""), "since": str(args.since or ""), "results": results}, ensure_ascii=False, indent=1, default=str)
        + "\n",
        encoding="utf-8",
    )
    print(f"\n结果已保存：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
