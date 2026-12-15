"""本机模拟执行端：替代 Nautilus Sandbox，账户状态写在文件里，进程重启后能恢复。

只在本机记账，不连接任何券商，也不会向 Webull 发出任何请求。

撮合规则（和回测口径一致）：
- 只接受市价单；按该股票最新一根已完成 K 线的收盘价成交（由行情客户端写入 PriceBook）。
- 费用：成交金额 × cost_rate（默认每边 2bp，近似价差 + 监管费）。
- 现金账户：买入金额 + 费用超过现金时拒单；卖出数量超过持仓时拒单（不允许做空）。

重启恢复：节点启动时打开对账（reconciliation），本执行端按账本报告各股票持仓，Nautilus 据此重建持仓；
现金通过账户状态事件报告。
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import override

from nautilus_trader import live, model
from nautilus_trader.live.clients import ExecutionClient, ExecutionClientFactory
from nautilus_trader.model import (
    AccountBalance,
    AccountId,
    AccountType,
    Currency,
    FillReport,
    LiquiditySide,
    Money,
    OmsType,
    OrderSide,
    OrderStatusReport,
    OrderType,
    PositionSide,
    PositionStatusReport,
    Price,
    Quantity,
    TradeId,
    Venue,
    VenueOrderId,
)

from wbquant.paper.ledger import PaperLedger

USD = Currency.from_str("USD")


class PriceBook:
    """各股票最新一根已完成 K 线的收盘价（股票代码 -> (结束时间 ns, 收盘价)）。行情客户端写，执行端读。"""

    def __init__(self) -> None:
        self._px: dict[str, tuple[int, float]] = {}

    def update(self, symbol: str, ts_ns: int, close: float) -> None:
        cur = self._px.get(symbol)
        if cur is None or ts_ns >= cur[0]:
            self._px[symbol] = (ts_ns, close)

    def last(self, symbol: str) -> tuple[int, float] | None:
        return self._px.get(symbol)


class PaperExecutionClient(ExecutionClient):
    def __init__(self, *, ledger: PaperLedger, prices: PriceBook, cost_rate: float, **kwargs) -> None:
        super().__init__(**kwargs)
        self._ledger = ledger
        self._prices = prices
        self._cost_rate = cost_rate
        self._seq = 0

    # ---------- 连接与账户 ----------
    async def _connect(self) -> None:
        self._emit_account()

    async def _disconnect(self) -> None:
        self._ledger.save()

    def _emit_account(self) -> None:
        cash = Money(round(self._ledger.cash, 2), USD)
        self.generate_account_state(
            balances=[AccountBalance(cash, Money(0, USD), cash)],
            margins=[],
            reported=True,
            ts_event=self.clock.timestamp_ns(),
        )

    # ---------- 对账（重启恢复） ----------
    @override
    async def _generate_order_status_reports(self, command) -> list[OrderStatusReport]:
        return []  # 市价单即时成交，不存在挂单

    @override
    async def _generate_fill_reports(self, command) -> list[FillReport]:
        return []

    @override
    async def _generate_position_status_reports(self, command) -> list[PositionStatusReport]:
        now = self.clock.timestamp_ns()
        venue = str(self.venue)
        reports = []
        for sym, h in self._ledger.positions.items():
            reports.append(
                PositionStatusReport(
                    account_id=self.account_id,
                    instrument_id=model.InstrumentId.from_str(f"{sym}.{venue}"),
                    position_side=PositionSide.LONG,
                    quantity=Quantity.from_int(h.qty),
                    ts_last=now,
                    ts_init=now,
                    avg_px_open=Decimal(str(round(h.avg_px, 6))),
                )
            )
        return reports

    # ---------- 下单 ----------
    async def _submit_order(self, command) -> None:
        order = command.order
        sym = str(order.instrument_id.symbol)
        if order.order_type != OrderType.MARKET:
            self.generate_order_denied(order, "paper broker accepts market orders only")
            return
        quote = self._prices.last(sym)
        if quote is None:
            self.generate_order_denied(order, f"no price yet for {sym}")
            return
        _, px = quote
        qty = int(order.quantity.as_double())
        notional = px * qty
        fee = notional * self._cost_rate
        side = "BUY" if order.side == OrderSide.BUY else "SELL"
        if side == "BUY" and notional + fee > self._ledger.cash + 1e-6:
            self.generate_order_denied(order, f"insufficient cash: need {notional + fee:.2f}, have {self._ledger.cash:.2f}")
            return
        if side == "SELL" and qty > self._ledger.qty(sym):
            self.generate_order_denied(order, f"cannot sell {qty} {sym}: only {self._ledger.qty(sym)} held")
            return

        now = self.clock.timestamp_ns()
        self._seq += 1
        venue_order_id = VenueOrderId(f"P{now}-{self._seq}")
        self.generate_order_submitted(order)
        self.generate_order_accepted(order, venue_order_id, now)
        self.generate_order_filled(
            order,
            venue_order_id,
            None,
            TradeId(f"T{now}-{self._seq}"),
            order.quantity,
            Price.from_str(f"{px:.2f}"),
            USD,
            Money(round(fee, 2), USD),
            LiquiditySide.TAKER,
            now,
        )
        self._ledger.apply_fill(sym, side, qty, round(px, 2), round(fee, 2), now, str(order.client_order_id))
        self._emit_account()

    @override
    async def _cancel_order(self, command: live.CancelOrder) -> None:
        pass  # 没有挂单可撤

    @override
    async def _cancel_all_orders(self, command: live.CancelAllOrders) -> None:
        pass


class PaperExecutionClientFactory(ExecutionClientFactory):
    """每个 agent 一个执行端：名字 = 虚拟交易所名 = 账户前缀，账本文件 = ledger_dir/<名字小写>.json。"""

    def __init__(self, ledger_dir: Path, prices: PriceBook, start_cash: float, cost_rate: float) -> None:
        self._dir = Path(ledger_dir)
        self._prices = prices
        self._start_cash = start_cash
        self._cost_rate = cost_rate

    def create(self, *, name, config, cache, clock, trader_id) -> PaperExecutionClient:
        return PaperExecutionClient(
            ledger=PaperLedger.open(self._dir / f"{name.lower()}.json", self._start_cash),
            prices=self._prices,
            cost_rate=self._cost_rate,
            name=name,
            config=config,
            cache=cache,
            clock=clock,
            trader_id=trader_id,
            venue=Venue(name),
            account_id=AccountId.from_str(f"{name}-001"),
            account_type=AccountType.CASH,
            oms_type=OmsType.NETTING,
            base_currency=USD,
        )
