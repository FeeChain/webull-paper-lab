"""测试用：用假行情启动一个完整的 Nautilus 节点 + 本机模拟执行端，按环境变量买/卖，打印恢复后的持仓与现金。
由 test_paper_exec.py 在子进程里运行（一个进程只能有一个节点）。参数：账本目录。"""
import asyncio, os, sys
from datetime import datetime, timedelta, timezone
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1]))
from nautilus_trader.common import Environment, LoggerConfig, LogLevel
from nautilus_trader.config import DataClientConfig, InstrumentProviderConfig, StrategyConfig
from nautilus_trader.live import LiveNode, RoutingConfig, ExecutionClientConfig
from nautilus_trader.model import TraderId, Currency, OrderSide, Quantity, TimeInForce, Venue
from nautilus_trader.trading import Strategy
from wbquant.adapter.bars import bar_type, instrument_id
from wbquant.adapter.data import WebullDataClientFactory
from wbquant.adapter.paper_exec import PaperExecutionClientFactory, PriceBook
from wbquant.webull_md import RawBar

class FakeMD:
    def get_bars(self, symbols, category, timespan, count, start_ms=None, end_ms=None):
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        return {s: [RawBar(s, now - timedelta(minutes=10 - i), "100", "101", "99", str(100 + i), "1000", "RTH") for i in range(5)] for s in symbols}

USD = Currency.from_str("USD")
V = "PROBE"
class Probe(Strategy):
    def __init__(self):
        super().__init__(StrategyConfig(order_id_tag="P", external_order_instrument_ids=[instrument_id("SPY", V)]))
    def on_start(self):
        self.request_bars(bar_type("SPY", 1, "MINUTE", V), limit=5)
    def on_historical_bars(self, bars):
        self.log.warning(f"before: pos={self.portfolio.net_position(instrument_id('SPY', V))} cash={self.portfolio.account(Venue(V)).balance_total(USD)}")
        if os.environ.get("SELL"):
            self.submit_order(self.order_factory.market(instrument_id("SPY", V), OrderSide.SELL, Quantity.from_int(int(os.environ["SELL"])), time_in_force=TimeInForce.DAY))
        if os.environ.get("BUY"):
            self.submit_order(self.order_factory.market(instrument_id("SPY", V), OrderSide.BUY, Quantity.from_int(int(os.environ["BUY"])), time_in_force=TimeInForce.DAY))
        self.clock.set_time_alert("report", datetime.now(timezone.utc) + timedelta(seconds=1), self.report)
    def report(self, event):
        acct = self.portfolio.account(Venue(V))
        print(f"RESULT pos={self.portfolio.net_position(instrument_id('SPY', V))} cash={acct.balance_total(USD).as_double():.2f} open={[str(p.id) for p in self.cache.positions_open()]}", flush=True)
    def on_order_filled(self, e): self.log.warning(f"filled {e.last_qty} @ {e.last_px} fee {e.commission}")
    def on_order_denied(self, e): print(f"DENIED {e.reason}", flush=True)

async def main():
    pb = PriceBook()
    routing = RoutingConfig(venues=[V])
    node = (LiveNode.builder("PAPER", TraderId.from_str("PAPER-001"), Environment.SANDBOX)
        .with_reconciliation(True)
        .with_delay_post_stop_secs(1)
        .with_logging(LoggerConfig(stdout_level=LogLevel.WARNING))
        .add_data_client("WEBULL", WebullDataClientFactory(md=FakeMD(), instruments=[("SPY", V)], prices=pb),
                         DataClientConfig(instrument_provider=InstrumentProviderConfig(load_all=True), routing=routing), routing=routing)
        .add_exec_client(V, PaperExecutionClientFactory(sys.argv[1], pb, 100_000, 0.0002), ExecutionClientConfig(routing=routing), routing=routing)
        .build())
    node.add_strategy(Probe())
    asyncio.get_running_loop().call_later(4, node.handle().stop)
    await node.run_async()
asyncio.run(main())
