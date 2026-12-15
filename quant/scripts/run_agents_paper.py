"""多 agent 模拟盘：Webull 实时分钟线/日线 + 本机模拟执行端（账本存文件）。不会、也无法向 Webull 下单。

用法：
  .venv/bin/python scripts/run_agents_paper.py                         # 全部 agent，一直跑，Ctrl-C 停止
  .venv/bin/python scripts/run_agents_paper.py --agents orb meanrev     # 只跑部分 agent
  .venv/bin/python scripts/run_agents_paper.py --duration 120          # 跑 120 秒自动停止（冒烟测试）
  .venv/bin/python scripts/run_agents_paper.py --book trial2           # 另开一本账（默认 main）
  .venv/bin/python scripts/leaderboard.py                              # 另开一个终端看排行榜

结构：一个进程、一个 Nautilus 节点、一个 Webull 行情连接（一个 token）。每个 agent 有自己的虚拟交易所
（如 MOMENTUM_AI），同一只股票在每个虚拟交易所各有一份（NVDA.MOMENTUM_AI），行情相同；每个虚拟交易所
挂一个本机模拟执行端和一个独立的 10 万美元现金账户，所以各 agent 的资金、持仓、成交互不影响。

一本账（book）= quant/paper/<book>/：
  ledgers/<agent>.json            现金与持仓（每笔成交后原子写入），<agent>.ledger.jsonl 成交流水
  <agent>/equity.jsonl 等          净值、成交、拒单、决策记录；state.json 决策状态（待执行订单、调仓计数等）
进程停掉再启动，会从账本和状态文件接着跑；要从 10 万美元重新开始，换一个 --book 名字。
"""

from __future__ import annotations

import argparse
import asyncio
import signal
import json
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nautilus_trader.common import Environment, LoggerConfig, LogLevel  # noqa: E402
from nautilus_trader.config import DataClientConfig, InstrumentProviderConfig  # noqa: E402
from nautilus_trader.live import ExecutionClientConfig, LiveNode, RoutingConfig  # noqa: E402
from nautilus_trader.model import TraderId  # noqa: E402

from wbquant.adapter.data import WebullDataClientFactory  # noqa: E402
from wbquant.adapter.paper_exec import PaperExecutionClientFactory, PriceBook  # noqa: E402
from wbquant.livelock import live_active  # noqa: E402
from wbquant.risk import live_risk_engine_config  # noqa: E402
from wbquant.strategies.agents import AGENT_NAMES_CN, AGENT_SPECS, CANDIDATE_GROUP, add_candidates, make_agent  # noqa: E402

# 候选策略（agents_candidates.toml）也在模拟盘里跑（2026-12-12 起）；--agents 不填时包括它们
CANDIDATES = add_candidates()

QUANT_DIR = Path(__file__).resolve().parents[1]
PAPER_DIR = QUANT_DIR / "paper"
START_CASH = 100_000
COST = Decimal("0.0002")  # 每边 2bp：近似价差 + 监管费（App 手动交易 0 佣金）
LOG_LEVELS = {"info": LogLevel.INFO, "warning": LogLevel.WARNING, "error": LogLevel.ERROR}


def venue_of(agent: str) -> str:
    return agent.upper()


def agent_meta(a: str) -> dict:
    """写进 meta.json 的 agent 信息：仪表盘按这里显示模拟盘实际在跑的 agent（名字、策略、分组）。"""
    cls, spec = AGENT_SPECS[a]
    info = {"venue": venue_of(a), "label": AGENT_NAMES_CN.get(a, a), "strategy": cls.__name__, **spec}
    if a in CANDIDATES:
        info["group"] = CANDIDATE_GROUP
    return info


def build_node(agents: list[str], book_dir: Path, log_level: str) -> LiveNode:
    instruments = [(s, venue_of(a)) for a in agents for s in AGENT_SPECS[a][1]["symbols"]]
    venues = [venue_of(a) for a in agents]
    prices = PriceBook()  # 行情客户端写入最新收盘价，执行端按它成交
    routing = RoutingConfig(venues=venues)
    builder = (
        LiveNode.builder("PAPER", TraderId.from_str("PAPER-001"), Environment.SANDBOX)
        .with_reconciliation(reconciliation=True)  # 启动时按账本恢复持仓
        .with_delay_post_stop_secs(1)
        .with_logging(LoggerConfig(stdout_level=LOG_LEVELS[log_level]))
        .with_risk_engine_config(live_risk_engine_config())  # 本机模拟成交，不限每秒下单笔数（默认 100 笔会拒掉同时建仓的单）
        .add_data_client(
            "WEBULL",
            WebullDataClientFactory(instruments=instruments, prices=prices),
            DataClientConfig(instrument_provider=InstrumentProviderConfig(load_all=True), routing=routing),
            routing=routing,
        )
    )
    exec_factory = PaperExecutionClientFactory(book_dir / "ledgers", prices, START_CASH, float(COST))
    for v in venues:
        r = RoutingConfig(venues=[v])
        builder = builder.add_exec_client(v, exec_factory, ExecutionClientConfig(routing=r), routing=r)
    node = builder.build()
    for a in agents:
        node.add_strategy(
            make_agent(a, record_dir=str(book_dir / a), warmup=True, venue=venue_of(a), execute="next_open")
        )
    return node


async def main_async(agents: list[str], book: str, duration: float | None, log_level: str) -> None:
    book_dir = PAPER_DIR / book
    book_dir.mkdir(parents=True, exist_ok=True)
    meta_path = book_dir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {
        "book": book,
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "start_cash": START_CASH,
        "cost_per_side": str(COST),
        "note": "虚拟账户（本机模拟执行端），与真实 Webull 账户无关",
        "sessions": [],
    }
    meta["sessions"].append({"started_utc": datetime.now(timezone.utc).isoformat(), "agents": agents})
    meta["agents"] = {**meta.get("agents", {}), **{a: agent_meta(a) for a in agents}}
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1, default=str) + "\n", encoding="utf-8")
    print(f"模拟盘账本：{book_dir}", flush=True)
    node = build_node(agents, book_dir, log_level)
    handle, loop = node.handle(), asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):  # 守护进程用 SIGTERM 让它正常收尾（后台进程会忽略 Ctrl-C）
        loop.add_signal_handler(sig, handle.stop)
    if duration:
        loop.call_later(duration, handle.stop)
    await node.run_async()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--agents", nargs="*", default=list(AGENT_SPECS), choices=list(AGENT_SPECS))
    ap.add_argument("--book", default="main", help="账本名（quant/paper/<book>）；换名字 = 从 10 万美元重新开始")
    ap.add_argument("--duration", type=float, default=None, help="运行秒数；不填则一直运行")
    ap.add_argument("--log-level", default="warning", choices=list(LOG_LEVELS))
    args = ap.parse_args()
    if live_active():
        print("真实下单界面正在运行（它和模拟盘共用一个 key），模拟盘不启动。关闭下单界面后再试。")
        return 3
    asyncio.run(main_async(args.agents, args.book, args.duration, args.log_level))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
