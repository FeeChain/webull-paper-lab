"""模拟盘：Webull 实时分钟线 + Nautilus Sandbox 模拟撮合。不会、也无法向 Webull 下单。

用法：
  .venv/bin/python scripts/run_paper.py --symbol SPY --duration 120   # 跑 120 秒后自动停止
  .venv/bin/python scripts/run_paper.py --symbol SPY                  # 一直跑，Ctrl-C 停止

执行端是 SandboxExecutionClient：订单只在本机内存里按最新 K 线撮合，账户是虚拟的 10 万美元。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nautilus_trader.adapters.sandbox import SandboxExecutionClientConfig, SandboxExecutionClientFactory  # noqa: E402
from nautilus_trader.common import Environment, LoggerConfig, LogLevel  # noqa: E402
from nautilus_trader.config import DataClientConfig, InstrumentProviderConfig  # noqa: E402
from nautilus_trader.execution import MakerTakerFeeModel  # noqa: E402
from nautilus_trader.live import LiveNode  # noqa: E402
from nautilus_trader.model import AccountId, AccountType, Currency, Money, OmsType, TraderId  # noqa: E402

from wbquant.adapter.bars import bar_type, instrument_id  # noqa: E402
from wbquant.adapter.data import VENUE, WebullDataClientFactory  # noqa: E402
from wbquant.strategies.demo import EmaCross, EmaCrossConfig  # noqa: E402

USD = Currency.from_str("USD")
START_CASH = 100_000
COST = Decimal("0.0002")  # 每边 2bp：近似价差 + 监管费（手动交易 0 佣金）


def build_node(symbol: str) -> LiveNode:
    node = (
        LiveNode.builder("PAPER", TraderId.from_str("PAPER-001"), Environment.SANDBOX)
        .with_reconciliation(reconciliation=False)
        .with_logging(LoggerConfig(stdout_level=LogLevel.INFO))
        .add_data_client(
            "WEBULL",
            WebullDataClientFactory(),
            DataClientConfig(instrument_provider=InstrumentProviderConfig(load_all=True)),
        )
        .add_simulated_exec_client(
            "WEBULL",
            SandboxExecutionClientFactory(),
            SandboxExecutionClientConfig(
                venue=VENUE,
                starting_balances=[Money(START_CASH, USD)],
                account_id=AccountId.from_str("WEBULL-PAPER-001"),
                base_currency=USD,
                oms_type=OmsType.NETTING,
                account_type=AccountType.CASH,
                fee_model=MakerTakerFeeModel(maker_rate=COST, taker_rate=COST),
                bar_execution=True,
            ),
        )
        .build()
    )
    node.add_strategy(
        EmaCross(
            EmaCrossConfig(
                order_id_tag=symbol,
                instrument_id=instrument_id(symbol),
                bar_type=bar_type(symbol, 1, "MINUTE"),
                alloc=0.95,
                fast=10,
                slow=30,
                warmup=True,
                verbose=True,
            )
        )
    )
    return node


async def main_async(symbol: str, duration: float | None) -> None:
    node = build_node(symbol)
    if duration:
        handle = node.handle()
        asyncio.get_running_loop().call_later(duration, handle.stop)
    await node.run_async()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="SPY")
    ap.add_argument("--duration", type=float, default=None, help="运行秒数；不填则一直运行")
    args = ap.parse_args()
    asyncio.run(main_async(args.symbol, args.duration))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
