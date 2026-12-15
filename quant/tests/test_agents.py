"""策略 agent 的逻辑测试：不联网，用人造 K 线。"""

import pytest
from datetime import datetime, timedelta
from pathlib import Path
from decimal import Decimal
from zoneinfo import ZoneInfo

from nautilus_trader.backtest import BacktestEngine
from nautilus_trader.common import LoggerConfig, LogLevel
from nautilus_trader.config import BacktestEngineConfig
from nautilus_trader.execution import MakerTakerFeeModel
from nautilus_trader.model import AccountType, Bar, Currency, Money, OmsType, TraderId

from wbquant.adapter.bars import bar_type, make_equity
from wbquant.adapter.data import VENUE
from wbquant.strategies.agents import (
    AGENT_SPECS,
    BuyAndHold,
    MomentumRotation,
    OpeningRangeBreakout,
    RsiMeanReversion,
    TrendFollow,
    make_agent,
)
from wbquant.strategies.portfolio import AgentConfig, Candle, MinuteAggregator, PortfolioAgent, aggregate_minutes

ET = ZoneInfo("America/New_York")
USD = Currency.from_str("USD")


def ns(dt: datetime) -> int:
    return int(dt.timestamp() * 1e9)


def et(h: int, m: int, day: int = 9) -> datetime:
    return datetime(2026, 12, day, h, m, tzinfo=ET)


def candle(dt: datetime, close: float, high: float | None = None, low: float | None = None) -> Candle:
    return Candle(ns(dt), close, high if high is not None else close, low if low is not None else close, close, 100)


def test_aggregate_minutes_buckets_by_close_time():
    ones = [Candle(ns(et(9, 31) + timedelta(minutes=i)), 10 + i, 11 + i, 9 + i, 10.5 + i, 1) for i in range(10)]
    fives = aggregate_minutes(ones, 5)
    assert [c.et.strftime("%H:%M") for c in fives] == ["09:35", "09:40"]
    assert (fives[0].open, fives[0].high, fives[0].low, fives[0].close, fives[0].volume) == (10, 15, 9, 14.5, 5)


def test_minute_aggregator_closes_on_last_minute_or_next_bucket():
    agg = MinuteAggregator(5)
    out = [agg.add(Candle(ns(et(9, 31) + timedelta(minutes=i)), 1, 1, 1, 1, 1)) for i in range(5)]
    assert [len(o) for o in out] == [0, 0, 0, 0, 1]  # 9:35 那根 1 分钟线一到就收线
    assert agg.add(Candle(ns(et(9, 36)), 1, 1, 1, 1, 1)) == []
    late = agg.add(Candle(ns(et(9, 41)), 1, 1, 1, 1, 1))  # 9:37~9:40 没有成交：下一桶的第一根到达时补收
    assert [c.et.strftime("%H:%M") for c in late] == ["09:40"]


def test_momentum_skips_recent_bars_ranks_and_keeps_buffer():
    a = MomentumRotation(AgentConfig(agent="m", symbols=["A", "B", "C", "D"], params=dict(lookback=2, skip=1, top_k=2, every=1, buffer=1)))
    series = {"A": [10, 11, 12, 1], "B": [10, 10, 9, 99], "C": [10, 12, 15, 1], "D": [10, 10, 10.5, 99]}
    for i in range(4):  # 最后一根（skip）不参与排名：A、D 的最后一天暴涨暴跌都不影响
        for s, v in series.items():
            a.update(s, candle(et(16, 0, 9 + i), v[i]))
    assert a.decide(0) == {"C": 0.5, "A": 0.5}


def test_momentum_buffer_keeps_holdings_still_in_top_k_plus_buffer():
    a = MomentumRotation(AgentConfig(agent="m", symbols=["A", "B", "C", "D"], params=dict(lookback=1, skip=0, top_k=2, every=1, buffer=1)))
    for day, vals in enumerate([dict(A=10, B=10, C=10, D=10), dict(A=12, B=9, C=15, D=11)]):
        for s, v in vals.items():
            a.update(s, candle(et(16, 0, 9 + day), v))
    assert set(a.decide(0)) == {"C", "A"}
    for s, v in dict(A=12.6, B=9, C=16, D=13.2).items():  # D 升到第 1，A 掉到第 3（仍在前 2+1 名内）
        a.update(s, candle(et(16, 0, 11), v))
    assert set(a.decide(0)) == {"C", "A"}


def test_momentum_regime_filter_goes_to_cash():
    a = MomentumRotation(AgentConfig(agent="m", symbols=["A", "SPY"], params=dict(lookback=1, skip=0, top_k=1, every=1, regime="SPY", regime_sma=3)))
    for v in (100, 101, 102):
        a.update("A", candle(et(16, 0), v))
        a.update("SPY", candle(et(16, 0), v))
    assert a.decide(0) == {"A": 1.0}
    for v in (90, 80):
        a.update("SPY", candle(et(16, 0), v))
        a.update("A", candle(et(16, 0), 200))
    assert a.decide(0) == {}  # SPY 跌破均线：空仓，SPY 本身从不进入排名


def test_trend_holds_above_band_and_keeps_position_inside_band():
    a = TrendFollow(AgentConfig(agent="t", symbols=["UP", "DN"], params=dict(sma=3, band=0.01)))
    for v_up, v_dn in ((1, 5), (2, 4), (3, 3)):
        a.update("UP", candle(et(16, 0), v_up))
        a.update("DN", candle(et(16, 0), v_dn))
    assert a.decide(0) == {"UP": 0.5}
    for v in (3, 3):  # 回落到均线附近（带宽内）：继续持有
        a.update("UP", candle(et(16, 0), v))
    a.update("UP", candle(et(16, 0), 2.99))
    assert a.decide(0) == {"UP": 0.5}
    a.update("UP", candle(et(16, 0), 2.0))  # 明显跌破：卖出
    assert a.decide(0) == {}


def test_rsi_mean_reversion_entry_exit_stop_and_rules():
    cfg = dict(agent="r", symbols=["X"], bar_spec="5-MINUTE", params=dict(rsi=3, atr=3, entry=25, exit=55, first_entry="10:00"))
    a = RsiMeanReversion(AgentConfig(**cfg))
    t = et(10, 0)
    prices = [100, 101, 102, 101, 99, 97, 95]  # 连跌 → RSI 低于 25
    for p in prices:
        t += timedelta(minutes=5)
        a.update("X", candle(t, p))
    assert a.decide(ns(t)) == {"X": 1.0}
    for p in (97, 99, 101):  # 反弹 → RSI 高于 55，退出
        t += timedelta(minutes=5)
        a.update("X", candle(t, p))
    assert a.decide(ns(t)) == {}
    for p in (99, 97, 95, 93):  # 同一天再跌也不再进场
        t += timedelta(minutes=5)
        a.update("X", candle(t, p))
    assert a.decide(ns(t)) == {}
    # 10:00 之前不进场
    b = RsiMeanReversion(AgentConfig(**cfg))
    t = et(9, 20)
    for p in prices:
        t += timedelta(minutes=5)
        b.update("X", candle(t, p))
    assert t.time() < et(10, 0).time() and b.decide(ns(t)) == {}
    # 15:50 之后强制空仓
    c = RsiMeanReversion(AgentConfig(**cfg))
    c.target = {"X": 1.0}
    assert c.decide(ns(et(15, 50))) == {}


def test_orb_needs_green_first_bar_volume_and_breakout():
    a = OpeningRangeBreakout(AgentConfig(agent="o", symbols=["X"], bar_spec="5-MINUTE", params=dict(relvol_days=5)))
    for day in range(1, 6):  # 5 天历史：第一根 5 分钟成交量 100
        a.update("X", Candle(ns(et(9, 35, day=day)), 100, 101, 99, 100.5, 100))
    # 第 6 天：第一根收阳、放量（200 ≥ 均值 100），区间 99~101
    a.update("X", Candle(ns(et(9, 35, day=8)), 100, 101, 99, 100.8, 200))
    a.update("X", candle(et(9, 40, day=8), 100.9))
    assert a.decide(ns(et(9, 40, day=8))) == {}
    a.update("X", candle(et(9, 45, day=8), 101.5))  # 突破 101
    w = a.decide(ns(et(9, 45, day=8)))
    stop = min(99, 101.5 * (1 - 0.004))  # 区间低点 99 更远
    assert w == {"X": min(0.01 / ((101.5 - stop) / 101.5), 0.25)}
    a.update("X", candle(et(9, 50, day=8), 98.9))  # 跌破止损 → 卖出
    assert a.decide(ns(et(9, 50, day=8))) == {}
    a.update("X", candle(et(9, 55, day=8), 102))  # 当天不再做第二次
    assert a.decide(ns(et(9, 55, day=8))) == {}
    # 第一根收阴的日子不做
    a.update("X", Candle(ns(et(9, 35, day=9)), 101, 102, 99, 99.5, 500))
    a.update("X", candle(et(9, 40, day=9), 103))
    assert a.decide(ns(et(9, 40, day=9))) == {}
    # 缩量的日子不做
    a.update("X", Candle(ns(et(9, 35, day=10)), 100, 101, 99, 100.8, 10))
    a.update("X", candle(et(9, 40, day=10), 103))
    assert a.decide(ns(et(9, 40, day=10))) == {}


def test_all_agent_specs_construct():
    for name in AGENT_SPECS:
        agent = make_agent(name)
        assert agent.cfg.agent == name and agent.cfg.symbols


class _Flip(PortfolioAgent):
    """测试用：每根 K 线在 A、B 之间满仓切换，检验先卖后买（现金账户不能透支）。"""

    def decide(self, ts):
        return {"A": 1.0} if len(self.equity_curve) % 2 == 0 else {"B": 1.0}


def _daily_bars(sym: str, prices: list[float]) -> list[Bar]:
    eq = make_equity(sym)
    bt = bar_type(sym, 1, "DAY")
    out = []
    for i, p in enumerate(prices):
        ts = ns(datetime(2026, 1, 5, 16, 0, tzinfo=ET) + timedelta(days=i))
        px = eq.make_price(p)
        out.append(Bar(bt, px, px, px, px, eq.make_qty(1000), ts, ts))
    return out


def _run(agent: PortfolioAgent, bars: list[Bar], symbols: list[str]) -> BacktestEngine:
    eng = BacktestEngine(BacktestEngineConfig(trader_id=TraderId.from_str("TEST-001"), logging=LoggerConfig(stdout_level=LogLevel.ERROR)))
    eng.add_venue(
        venue=VENUE,
        oms_type=OmsType.NETTING,
        account_type=AccountType.CASH,
        base_currency=USD,
        starting_balances=[Money(100_000, USD)],
        fee_model=MakerTakerFeeModel(maker_rate=Decimal("0.0002"), taker_rate=Decimal("0.0002")),
        bar_execution=True,
    )
    for s in symbols:
        eng.add_instrument(make_equity(s))
    eng.add_data(sorted(bars, key=lambda b: b.ts_event))
    eng.add_strategy(agent)
    eng.run()
    return eng


def test_engine_rebalance_sells_before_buys_without_rejections():
    agent = _Flip(AgentConfig(agent="flip", symbols=["A", "B"], order_id_tag="FLIP"))
    bars = _daily_bars("A", [100, 101, 102, 103, 104, 105]) + _daily_bars("B", [50, 50, 51, 52, 53, 54])
    eng = _run(agent, bars, ["A", "B"])
    fills = eng.generate_order_fills_report()
    orders = eng.generate_orders_report()
    assert len(agent.equity_curve) == 6
    assert len(fills) == 11  # 第一天只买 A，之后每天卖一只、买另一只
    assert (orders["status"] == "FILLED").all()
    last_eq = agent.equity_curve[-1][1]
    assert 105_000 < last_eq < 108_000  # 95% 仓位吃到五段约 1%~2% 的涨幅
    eng.dispose()


def test_engine_buy_and_hold_trades_once():
    agent = BuyAndHold(AgentConfig(agent="bh", symbols=["A"], order_id_tag="BH"))
    eng = _run(agent, _daily_bars("A", [100, 120, 150, 200, 300]), ["A"])
    assert len(eng.generate_order_fills_report()) == 1
    assert agent.positions() == {"A": 950}
    eng.dispose()


def test_next_open_mode_defers_daily_decision_to_next_morning():
    """模拟盘的日线策略：收盘后决策，第二天 9:35 ET 之后随第一根 1 分钟线成交。"""
    eq = make_equity("A")
    day_bt, min_bt = bar_type("A", 1, "DAY"), bar_type("A", 1, "MINUTE")
    px = eq.make_price
    t_day = ns(datetime(2026, 12, 9, 16, 0, tzinfo=ET))
    vol = eq.make_qty(1_000_000)  # 成交量要足：撮合引擎按 K 线成交量限制每个价位能成交的数量
    bars = [Bar(day_bt, px(100), px(100), px(100), px(100), vol, t_day, t_day)]
    for i, p in enumerate([101, 102, 103, 104, 105, 106]):  # 12-10 9:31 ~ 9:36
        t = ns(datetime(2026, 12, 10, 9, 31 + i, tzinfo=ET))
        bars.append(Bar(min_bt, px(p), px(p), px(p), px(p), vol, t, t))
    agent = BuyAndHold(AgentConfig(agent="bh", symbols=["A"], order_id_tag="BH", execute="next_open"))
    eng = _run(agent, bars, ["A"])
    fills = eng.generate_order_fills_report()
    assert len(fills) == 1
    assert float(fills["avg_px"].iloc[0]) == 105.0  # 9:35 那根 1 分钟线的收盘价
    assert agent.positions() == {"A": 904}  # 按 9:35 价格 105 计算：floor(100000*0.95/105)
    eng.dispose()


def test_agent_config_file_groups_disabled_and_validation(tmp_path):
    from wbquant.strategies.agents import load_agent_specs
    from wbquant.universe import AI_UNIVERSE

    cfg = tmp_path / "agents.toml"
    cfg.write_text(
        """
[agents.safe]
label = "保守"
strategy = "TrendFollow"
symbols = ["@AI_UNIVERSE", "SPY", "NVDA"]
alloc = 0.5
params = { sma = 200 }

[agents.off]
strategy = "BuyAndHold"
symbols = ["SPY"]
enabled = false
""",
        encoding="utf-8",
    )
    specs, labels = load_agent_specs(cfg)
    assert list(specs) == ["safe"] and labels == {"safe": "保守"}
    cls, kw = specs["safe"]
    assert cls is TrendFollow and kw["alloc"] == 0.5 and kw["params"] == {"sma": 200}
    assert kw["symbols"] == AI_UNIVERSE + ["SPY"]  # 组展开、去重（NVDA 已在组里）
    for bad in ('strategy = "Nope"\nsymbols = ["SPY"]', 'strategy = "BuyAndHold"\nsymbols = ["@NOPE"]', 'strategy = "BuyAndHold"\nsymbols = ["SPY"]\ntypo = 1'):
        cfg.write_text(f"[agents.x]\n{bad}\n", encoding="utf-8")
        with pytest.raises(ValueError):
            load_agent_specs(cfg)


def _run_cfg(agent: PortfolioAgent, bars: list[Bar], symbols: list[str], risk=None) -> BacktestEngine:
    kw = {"risk_engine": risk} if risk is not None else {}
    eng = BacktestEngine(BacktestEngineConfig(trader_id=TraderId.from_str("TEST-001"), logging=LoggerConfig(stdout_level=LogLevel.ERROR), **kw))
    eng.add_venue(
        venue=VENUE,
        oms_type=OmsType.NETTING,
        account_type=AccountType.CASH,
        base_currency=USD,
        starting_balances=[Money(10_000_000, USD)],
        fee_model=MakerTakerFeeModel(maker_rate=Decimal("0.0002"), taker_rate=Decimal("0.0002")),
        bar_execution=True,
    )
    for s in symbols:
        eng.add_instrument(make_equity(s))
    eng.add_data(sorted(bars, key=lambda b: b.ts_event))
    eng.add_strategy(agent)
    eng.run()
    return eng


def test_more_than_100_orders_at_once_are_not_denied():
    """150 只等权一次建仓 = 同一时刻 150 笔单。Nautilus 默认每秒最多 100 笔，多出的被拒；
    wbquant.risk 放开这个限制后应全部成交（2026-12-12：模拟盘周一同时建仓会超过 100 笔）。"""
    from wbquant.risk import risk_engine_config

    syms = [f"S{i:03d}" for i in range(150)]
    bars = [b for s in syms for b in _daily_bars(s, [100, 101, 102])]

    default = BuyAndHold(AgentConfig(agent="bh_default", symbols=syms, order_id_tag="BHD"))
    eng = _run_cfg(default, bars, syms)
    assert default.n_rejected > 0  # 记录默认限制确实存在
    eng.dispose()

    agent = BuyAndHold(AgentConfig(agent="bh", symbols=syms, order_id_tag="BH"))
    eng = _run_cfg(agent, bars, syms, risk=risk_engine_config())
    assert agent.n_rejected == 0
    assert len(eng.generate_order_fills_report()) == 150
    assert len(agent.positions()) == 150
    eng.dispose()


def test_paper_node_builds_with_unthrottled_risk_engine(tmp_path):
    """模拟盘节点（全部 39 个 agent）带着放宽后的风控配置能正常建好；只建不跑，不联网。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location("run_agents_paper", Path(__file__).resolve().parents[1] / "scripts" / "run_agents_paper.py")
    rap = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rap)
    node = rap.build_node(list(rap.AGENT_SPECS), tmp_path, next(iter(rap.LOG_LEVELS)))
    assert node is not None
