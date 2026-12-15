"""测试用：在完整的模拟盘节点（假行情、本机模拟执行端，不联网）里，让一个 150 只股票的等权 agent 同时下 150 笔单，
统计被风控拒绝（denied）的笔数。Nautilus 默认每秒最多 100 笔；模拟盘用 wbquant.risk.live_risk_engine_config 放开。
由 test_paper_agent_node.py 在子进程里运行（一个进程只能有一个节点）。参数：账本目录、default|live。
打印一行 JSON：{"denied": n, "rejected": n, "orders": n}。"""
import asyncio, json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from nautilus_trader.common import Environment, LoggerConfig, LogLevel
from nautilus_trader.config import DataClientConfig, InstrumentProviderConfig
from nautilus_trader.live import ExecutionClientConfig, LiveNode, RoutingConfig
from nautilus_trader.model import TraderId
from paper_agent_probe import FakeMD
from wbquant.adapter.data import WebullDataClientFactory
from wbquant.adapter.paper_exec import PaperExecutionClientFactory, PriceBook
from wbquant.risk import live_risk_engine_config
from wbquant.strategies.agents import BuyAndHold
from wbquant.strategies.portfolio import AgentConfig

N = 150


async def main():
    book, mode = Path(sys.argv[1]), sys.argv[2]
    venue = "RATE"
    symbols = [f"S{i:03d}" for i in range(N)]
    pb = PriceBook()
    routing = RoutingConfig(venues=[venue])
    builder = (LiveNode.builder("PAPER", TraderId.from_str("PAPER-001"), Environment.SANDBOX)
        .with_reconciliation(True)
        .with_delay_post_stop_secs(1)
        .with_logging(LoggerConfig(stdout_level=LogLevel.ERROR)))
    if mode == "live":
        builder = builder.with_risk_engine_config(live_risk_engine_config())
    node = (builder
        .add_data_client("WEBULL", WebullDataClientFactory(md=FakeMD(), instruments=[(s, venue) for s in symbols], prices=pb),
                         DataClientConfig(instrument_provider=InstrumentProviderConfig(load_all=True), routing=routing), routing=routing)
        .add_exec_client(venue, PaperExecutionClientFactory(book / "ledgers", pb, 10_000_000, 0.0002), ExecutionClientConfig(routing=routing), routing=routing)
        .build())
    agent = BuyAndHold(AgentConfig(agent="rate", symbols=symbols, order_id_tag="RATE", venue=venue, warmup=5,
                                   record_dir=str(book / "rate"), execute="next_open"))
    node.add_strategy(agent)
    loop = asyncio.get_running_loop()
    loop.call_later(4, lambda: agent.rebalance({s: 1.0 / N for s in symbols}))  # 同一时刻 150 笔买单
    loop.call_later(7, node.handle().stop)
    await node.run_async()
    rows = [json.loads(x) for x in (book / "rate" / "reject.jsonl").read_text().splitlines()] if (book / "rate" / "reject.jsonl").exists() else []
    print(json.dumps({"denied": sum(r.get("event") == "denied" for r in rows), "rejected": sum(r.get("event") == "rejected" for r in rows),
                      "fills": len((book / "rate" / "fill.jsonl").read_text().splitlines()) if (book / "rate" / "fill.jsonl").exists() else 0}))

if __name__ == "__main__":
    asyncio.run(main())
