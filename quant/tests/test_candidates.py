"""候选策略的逻辑测试：不联网，用人造日线。"""

import math
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from wbquant.strategies.candidates import InverseVol, LowVolSelect, Rsi2Pullback, VolManaged, _quantile
from wbquant.strategies.portfolio import AgentConfig, Candle

ET = ZoneInfo("America/New_York")
D0 = datetime(2024, 1, 2, 16, 0, tzinfo=ET)


def c(i: int, close: float) -> Candle:
    return Candle(int((D0 + timedelta(days=i)).timestamp() * 1e9), close, close, close, close, 100)


def feed(agent, series: dict[str, list[float]], start: int = 0) -> None:
    """像模拟盘预热那样一只股票一只股票地送（不按日期交错）。"""
    for s, xs in series.items():
        for i, x in enumerate(xs):
            agent.update(s, c(start + i, x))
        agent.last_close[s] = xs[-1]


def zigzag(n: int, amp: float, base: float = 100.0) -> list[float]:
    return [base * (1 + (amp if i % 2 else -amp)) for i in range(n)]


def test_quantile_matches_linear_interpolation():
    assert _quantile([1, 2, 3, 4], 0.5) == 2.5
    assert math.isclose(_quantile([0, 10], 0.8), 8.0)


def test_inverse_vol_gives_calmer_stock_more_weight_and_fills_new_listing():
    a = InverseVol(AgentConfig(agent="iv", symbols=["CALM", "WILD", "NEW"], params=dict(every=21, window=20)))
    feed(a, {"CALM": zigzag(30, 0.01), "WILD": zigzag(30, 0.03), "NEW": [50.0, 51.0]})
    w = a.decide(0)
    assert math.isclose(sum(w.values()), 1.0)
    assert w["CALM"] > w["WILD"] * 2.5  # 波动约 1/3 → 权重约 3 倍
    assert min(w["CALM"], w["WILD"]) < w["NEW"] < max(w["CALM"], w["WILD"])  # 新股按中位数
    assert all(a.decide(0) is None for _ in range(20))  # 之后每 21 根才调一次
    assert a.decide(0) is not None


def test_low_vol_select_holds_lowest_third_and_equal_weights_before_enough_history():
    syms = [f"S{i}" for i in range(6)]
    a = LowVolSelect(AgentConfig(agent="lv", symbols=syms, params=dict(every=21, window=50, min_obs=40, frac=1 / 3)))
    feed(a, {s: zigzag(10, 0.01 * (i + 1)) for i, s in enumerate(syms)})
    assert a.decide(0) == {s: 1 / 6 for s in syms}  # 历史不够：等权全部
    b = LowVolSelect(AgentConfig(agent="lv", symbols=syms, params=dict(every=21, window=50, min_obs=40, frac=1 / 3)))
    feed(b, {s: zigzag(60, 0.01 * (i + 1)) for i, s in enumerate(syms)})
    assert b.decide(0) == {"S0": 0.5, "S1": 0.5}


def test_vol_managed_cuts_exposure_in_a_volatility_spike_and_restores_when_calm():
    p = dict(every=21, check=1, window=5, lookback=40, pct=0.8, floor=0.3, min_change=0.10)
    a = VolManaged(AgentConfig(agent="vm", symbols=["A", "B"], params=p))
    calm = zigzag(60, 0.005)
    feed(a, {"A": calm, "B": calm})
    assert a.decide(0) == {"A": 0.5, "B": 0.5}  # 平静：满仓等权
    spike = zigzag(6, 0.05)
    feed(a, {"A": spike, "B": spike}, start=60)  # 每只单独送：组合收益要在 decide 里按日期对齐
    w = a.decide(0)
    assert w is not None and math.isclose(sum(w.values()), a.exposure)
    assert 0.3 <= a.exposure < 0.5
    feed(a, {"A": zigzag(40, 0.005), "B": zigzag(40, 0.005)}, start=66)
    a.decide(0)
    assert a.exposure == 1.0


def test_vol_managed_waits_for_history_and_keeps_equal_weight():
    a = VolManaged(AgentConfig(agent="vm", symbols=["A", "B"], params=dict(window=20, lookback=252)))
    feed(a, {"A": zigzag(30, 0.02), "B": zigzag(30, 0.02)})
    assert a.decide(0) == {"A": 0.5, "B": 0.5} and a.exposure == 1.0


def test_rsi2_buys_pullback_in_uptrend_exits_above_short_average_and_caps_positions():
    a = Rsi2Pullback(AgentConfig(agent="r", symbols=["UP", "DOWN"], params=dict(sma_long=20, sma_exit=5, entry=10, max_pos=1)))
    up = [100 + i for i in range(25)] + [122.0, 120.0, 118.0]  # 长期上涨后连跌三天，仍在 20 日均线之上
    down = [200 - i for i in range(25)] + [170.0, 160.0]  # 在长期均线之下：不买
    feed(a, {"UP": up, "DOWN": down})
    assert a.rsi("UP") < 10
    assert a.decide(0) == {"UP": 1.0}
    a.update("UP", c(28, 119.0))
    assert a.decide(0) is None  # 还在 5 日均线下：继续拿
    a.update("UP", c(29, 130.0))
    assert a.decide(0) == {}  # 站上 5 日均线：卖出


# ---------- 高抛低吸（SwingBand） ----------
from wbquant.strategies.candidates import SwingBand  # noqa: E402


class _Swing(SwingBand):
    """替身账户：不经过 Nautilus，直接按返回的目标权重"成交"。"""

    def __init__(self, cfg):
        super().__init__(cfg)
        self._qty = {}
        self._cash = 0.0

    def qty(self, s):
        return self._qty.get(s, 0)

    def cash(self):
        return self._cash

    def step(self, i, prices):
        for s, px in prices.items():
            self.update(s, c(i, px))
            self.last_close[s] = px
        w = self.decide(0)
        if w is not None:  # 按收盘价成交到目标（允许零碎股，便于算账）
            eq = self._cash + sum(q * prices[s] for s, q in self._qty.items())
            new = {s: eq * w.get(s, 0.0) / prices[s] for s in prices}
            self._cash = eq - sum(new[s] * prices[s] for s in new)
            self._qty = new
        return w


def run_swing(series, **params):
    a = _Swing(AgentConfig(agent="sw", symbols=["X"], params=dict(window=5, k=1.0, **params)))
    a._cash = 1000.0
    for i, px in enumerate(series):
        a.step(i, {"X": px})
    return a


def test_swing_sells_high_buys_back_low_and_ends_with_more_shares():
    a = run_swing([100, 100, 100, 100, 100, 100, 100] + [100, 112] + [100, 100, 100, 100, 88])
    assert a.qty("X") > 10.0 * 1.15  # 一开始 10 股；112 卖出、88 买回 → 股数明显变多
    assert a.out_since == {}


def test_swing_misses_one_way_rally_without_guard_and_buys_back_with_guard():
    rally = [100] * 7 + [112, 125, 140, 155, 170, 185, 200, 215, 230, 245]
    full = run_swing(rally)  # 全仓：卖了以后一路涨，回不来
    assert full.qty("X") == 0 and full.cash() > 1000
    guard = run_swing(rally, core=0.5, max_out=3)  # 半底仓 + 3 天没跌回就追回
    assert guard.qty("X") > 0 and "X" not in guard.out_since


def test_swing_core_keeps_half_when_selling():
    a = run_swing([100] * 7 + [115], core=0.5)
    assert abs(a.qty("X") - 5.0) < 1e-9 and abs(a.bucket["X"] - 575.0) < 1e-6
