"""两个最简单的策略，用来验证"数据 → 策略 → 模拟成交 → 记账 → 报表"整条链路。

- BuyAndHold：第一根 K 线满仓买入，之后不动。这就是"基准"。
- EmaCross：快均线在慢均线上方就持有，下穿就清仓（经典趋势跟随，只做多）。
"""

from __future__ import annotations

from nautilus_trader.indicators import ExponentialMovingAverage
from nautilus_trader.model import Bar

from wbquant.strategies.common import LongOnlyStrategy, SingleAssetConfig


class BuyAndHold(LongOnlyStrategy):
    def on_start(self) -> None:
        self.subscribe_bars(self.cfg.bar_type)

    def on_bar(self, bar: Bar) -> None:
        if self.position_qty() == 0:
            self.target_weight(1.0, bar.close.as_double())
        self.record(bar)


class EmaCrossConfig(SingleAssetConfig):
    def __init__(self, *, fast: int = 20, slow: int = 50, warmup: bool = False, verbose: bool = False, **kwargs) -> None:
        super().__init__(**kwargs)
        self.fast = fast
        self.slow = slow
        self.warmup = warmup  # 实盘/模拟盘启动时先拉历史 K 线把均线算好（只算指标，不下单）
        self.verbose = verbose


class EmaCross(LongOnlyStrategy):
    def __init__(self, config: EmaCrossConfig) -> None:
        super().__init__(config)
        self.fast = ExponentialMovingAverage(config.fast)
        self.slow = ExponentialMovingAverage(config.slow)

    def on_start(self) -> None:
        if self.cfg.warmup:
            self.request_bars(self.cfg.bar_type, limit=self.cfg.slow * 3)
        self.subscribe_bars(self.cfg.bar_type)

    def on_historical_bars(self, bars) -> None:
        for bar in bars:
            close = bar.close.as_double()
            self.fast.update_raw(close)
            self.slow.update_raw(close)
        self.log.info(
            f"warm-up: {len(bars)} historical bars, ema{self.cfg.fast}={self.fast.value:.2f} "
            f"ema{self.cfg.slow}={self.slow.value:.2f} ready={self.slow.initialized}"
        )

    def on_bar(self, bar: Bar) -> None:
        if self.cfg.verbose:
            self.log.info(f"bar {bar}  ema{self.cfg.fast}={self.fast.value:.2f} ema{self.cfg.slow}={self.slow.value:.2f}")
        close = bar.close.as_double()
        self.fast.update_raw(close)
        self.slow.update_raw(close)
        if self.fast.initialized and self.slow.initialized:
            want_long = self.fast.value > self.slow.value
            holding = self.position_qty() > 0
            if want_long and not holding:
                self.target_weight(1.0, close)
            elif not want_long and holding:
                self.target_position(0)
        self.record(bar)
