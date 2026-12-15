"""策略共用的小工具：资金/持仓查询、按目标仓位下市价单、记录逐根 K 线的账户净值。

所有策略都是"只做多、不加杠杆"：仓位只在 0 到 alloc×净值 之间变化。
"""

from __future__ import annotations

import math

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model import Bar, BarType, Currency, InstrumentId, OrderSide, Quantity, TimeInForce
from nautilus_trader.trading import Strategy

USD = Currency.from_str("USD")


class SingleAssetConfig(StrategyConfig):
    """单只股票策略的通用参数。order_id_tag 用来区分同一策略类的多个实例。"""

    def __init__(self, *, instrument_id: InstrumentId, bar_type: BarType, alloc: float = 0.95, **_kwargs) -> None:
        super().__init__()
        self.instrument_id = instrument_id
        self.bar_type = bar_type
        self.alloc = alloc


class LongOnlyStrategy(Strategy):
    """提供 equity()/position_qty()/target_position()，并在每根 K 线后记录净值。"""

    def __init__(self, config: SingleAssetConfig) -> None:
        super().__init__(config)
        self.cfg = config
        self.equity_curve: list[tuple[int, float]] = []
        self._last_close: float | None = None

    # ----- 账户与持仓 -----
    def cash(self) -> float:
        account = self.portfolio.account(self.cfg.instrument_id.venue)
        bal = account.balance_total(USD) if account is not None else None
        return float(bal.as_double()) if bal is not None else 0.0

    def position_qty(self) -> int:
        return int(self.portfolio.net_position(self.cfg.instrument_id))

    def equity(self, price: float) -> float:
        return self.cash() + self.position_qty() * price

    # ----- 下单：调整到目标股数 -----
    def target_position(self, target_qty: int) -> None:
        delta = target_qty - self.position_qty()
        if delta == 0:
            return
        side = OrderSide.BUY if delta > 0 else OrderSide.SELL
        order = self.order_factory.market(
            instrument_id=self.cfg.instrument_id,
            order_side=side,
            quantity=Quantity.from_int(abs(delta)),
            time_in_force=TimeInForce.DAY,
        )
        self.submit_order(order)

    def target_weight(self, weight: float, price: float) -> None:
        """按净值的比例调整仓位（0 = 空仓，1 = 满仓的 alloc）。"""
        weight = max(0.0, min(1.0, weight))
        qty = math.floor(self.equity(price) * self.cfg.alloc * weight / price)
        self.target_position(qty)

    # ----- 净值记录（每根 K 线结束时） -----
    def record(self, bar: Bar) -> None:
        close = bar.close.as_double()
        self._last_close = close
        self.equity_curve.append((bar.ts_event, self.equity(close)))
