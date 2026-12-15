"""用本地历史数据跑回测，并把几个策略放在一起比较。

用法：
  .venv/bin/python scripts/run_backtest.py                 # 默认 SPY 日线：买入持有 vs 均线交叉
  .venv/bin/python scripts/run_backtest.py --symbol QQQ

成交假设（写在这里，结果解读时要记得）：
- 用 K 线撮合：策略在一根 K 线收盘后下市价单，按这根 K 线的收盘价成交（日线等于"收盘价成交"）。
- 交易成本：Webull 香港手动买美股 0 佣金；API 下单佣金未获官方确认。
  这里用"每边按成交金额 0.02%"近似价差 + 美国监管费，可用 --cost-bps 调整（例如 5 做压力测试）。
- 只做多、不加杠杆、整数股。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nautilus_trader.backtest import BacktestEngine  # noqa: E402
from nautilus_trader.common import LoggerConfig, LogLevel  # noqa: E402
from nautilus_trader.config import BacktestEngineConfig  # noqa: E402
from nautilus_trader.execution import MakerTakerFeeModel  # noqa: E402
from nautilus_trader.model import AccountType, Currency, Money, OmsType, TraderId  # noqa: E402
from nautilus_trader.persistence import ParquetDataCatalog  # noqa: E402

from wbquant.adapter.bars import bar_type, make_equity  # noqa: E402
from wbquant.adapter.data import VENUE  # noqa: E402
from wbquant.metrics import summarize  # noqa: E402
from wbquant.strategies.common import SingleAssetConfig  # noqa: E402
from wbquant.strategies.demo import BuyAndHold, EmaCross, EmaCrossConfig  # noqa: E402

QUANT_DIR = Path(__file__).resolve().parents[1]
CATALOG_DIR = QUANT_DIR / "data" / "catalog"
REPORT_DIR = QUANT_DIR / "reports"
START_CASH = 100_000
DEFAULT_COST_BPS = 2
USD = Currency.from_str("USD")


def run_one(name: str, make_strategy, instrument, bars, cost_bps: float) -> dict:
    engine = BacktestEngine(
        BacktestEngineConfig(
            trader_id=TraderId.from_str("BACKTEST-001"),
            logging=LoggerConfig(stdout_level=LogLevel.WARNING),
        )
    )
    rate = Decimal(str(cost_bps)) / Decimal(10_000)
    engine.add_venue(
        venue=VENUE,
        oms_type=OmsType.NETTING,
        account_type=AccountType.CASH,
        base_currency=USD,
        starting_balances=[Money(START_CASH, USD)],
        fee_model=MakerTakerFeeModel(maker_rate=rate, taker_rate=rate),
        bar_execution=True,
    )
    engine.add_instrument(instrument)
    engine.add_data(bars)
    strategy = make_strategy()
    engine.add_strategy(strategy)
    engine.run()
    result = engine.get_result()
    fills = engine.generate_order_fills_report()
    stats = summarize(strategy.equity_curve, START_CASH, periods_per_year=252)
    stats.update(name=name, fills=0 if fills is None else len(fills), nautilus_returns=result.stats_returns)
    engine.dispose()
    return stats


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="SPY")
    ap.add_argument("--cost-bps", type=float, default=DEFAULT_COST_BPS, help="每边交易成本，基点")
    args = ap.parse_args()

    catalog = ParquetDataCatalog(str(CATALOG_DIR))
    bt = bar_type(args.symbol, 1, "DAY")
    bars = catalog.query_bars(identifiers=[str(bt)])
    if not bars:
        print(f"没有 {bt} 的本地数据，先运行 scripts/download_history.py")
        return 1
    instrument = make_equity(args.symbol)
    first = datetime.fromtimestamp(bars[0].ts_event / 1e9, timezone.utc)
    last = datetime.fromtimestamp(bars[-1].ts_event / 1e9, timezone.utc)
    print(f"{args.symbol} 日线 {len(bars)} 根：{first:%Y-%m-%d} → {last:%Y-%m-%d}，起始资金 ${START_CASH:,}，每边成本 {args.cost_bps} bp\n")

    base = dict(instrument_id=instrument.id, bar_type=bt, alloc=0.95)
    runs = [
        ("买入持有", lambda: BuyAndHold(SingleAssetConfig(order_id_tag="BH", **base))),
        ("均线交叉 20/50", lambda: EmaCross(EmaCrossConfig(order_id_tag="EMA", fast=20, slow=50, **base))),
    ]
    results = [run_one(name, mk, instrument, bars, args.cost_bps) for name, mk in runs]

    print(f"{'策略':<14}{'期末净值':>12}{'总收益':>9}{'年化':>8}{'最大回撤':>9}{'夏普':>7}{'成交笔数':>9}")
    for r in results:
        print(
            f"{r['name']:<14}{r['final_equity']:>12,.0f}{r['total_return']:>9.1%}{r['cagr']:>8.1%}"
            f"{r['max_drawdown']:>9.1%}{r['sharpe']:>7.2f}{r['fills']:>9d}"
        )

    REPORT_DIR.mkdir(exist_ok=True)
    out = REPORT_DIR / f"backtest_{args.symbol}_daily_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(f"\n结果已保存：{out}")
    print("\nNautilus 自带收益统计（均线交叉）：")
    for k, v in results[1]["nautilus_returns"].items():
        print(f"  {k}: {v:.4f}" if isinstance(v, float) else f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
