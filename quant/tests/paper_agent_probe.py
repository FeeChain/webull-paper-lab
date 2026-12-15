"""测试用：用假行情（不联网）启动完整的 Nautilus 节点 + 本机模拟执行端，跑一个真实的日线 agent（next_open、预热），
检查"启动时补做漏掉的收盘决定"和"引擎写 mark.json 估值"。由 test_paper_agent_node.py 在子进程里运行（一个进程只能有一个节点）。
参数：账本目录、agent 名。"""
import asyncio, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nautilus_trader.common import Environment, LoggerConfig, LogLevel
from nautilus_trader.config import DataClientConfig, InstrumentProviderConfig
from nautilus_trader.live import ExecutionClientConfig, LiveNode, RoutingConfig
from nautilus_trader.model import TraderId
from wbquant.adapter.data import WebullDataClientFactory
from wbquant.adapter.paper_exec import PaperExecutionClientFactory, PriceBook
from wbquant.strategies.agents import AGENT_SPECS, add_candidates, make_agent
from wbquant.webull_md import RawBar


def daily_dates(n: int = 300) -> list:
    """最近 n 个工作日（含今天；今天的日线没走完时数据端会自己过滤掉）。"""
    d, out = datetime.now(timezone.utc).date(), []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return sorted(out)


class FakeMD:
    def get_bars(self, symbols, category, timespan, count, start_ms=None, end_ms=None):
        if timespan == "D":
            days = daily_dates()
            return {s: [RawBar(s, datetime(d.year, d.month, d.day, 5, tzinfo=timezone.utc), "100", "101", "99", f"{100 + i * 0.1:.2f}", "1000", "")
                        for i, d in enumerate(days)] for s in symbols}
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        return {s: [RawBar(s, now - timedelta(minutes=10 - i), "100", "101", "99", "150", "1000", "RTH") for i in range(5)] for s in symbols}


async def main():
    book, agent = Path(sys.argv[1]), sys.argv[2]
    add_candidates()
    venue = agent.upper()
    symbols = AGENT_SPECS[agent][1]["symbols"]
    pb = PriceBook()
    routing = RoutingConfig(venues=[venue])
    node = (LiveNode.builder("PAPER", TraderId.from_str("PAPER-001"), Environment.SANDBOX)
        .with_reconciliation(True)
        .with_delay_post_stop_secs(1)
        .with_logging(LoggerConfig(stdout_level=LogLevel.WARNING))
        .add_data_client("WEBULL", WebullDataClientFactory(md=FakeMD(), instruments=[(s, venue) for s in symbols], prices=pb),
                         DataClientConfig(instrument_provider=InstrumentProviderConfig(load_all=True), routing=routing), routing=routing)
        .add_exec_client(venue, PaperExecutionClientFactory(book / "ledgers", pb, 100_000, 0.0002), ExecutionClientConfig(routing=routing), routing=routing)
        .build())
    node.add_strategy(make_agent(agent, record_dir=str(book / agent), warmup=True, venue=venue, execute="next_open"))
    asyncio.get_running_loop().call_later(6, node.handle().stop)
    await node.run_async()

if __name__ == "__main__":
    asyncio.run(main())
