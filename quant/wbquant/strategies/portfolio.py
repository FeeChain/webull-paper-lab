"""多股票组合策略的基类：每个 agent 一个实例、一个独立虚拟账户。

子类只需要实现两件事：
- update(sym, candle)：用一根 K 线更新指标（历史预热和实时都会调用）。
- decide(ts_ns) -> {symbol: 权重} 或 None：同一时刻所有股票的 K 线都到齐后调用一次，
  返回目标权重（0~1，按"净值 × alloc"分配）；None 表示这次不调仓。

基类负责：订阅与预热、同一时刻的 K 线同步、按目标权重调仓（先卖后买、带容差避免来回小额交易）、
净值与成交记录（回测存内存；模拟盘另外写 JSONL）。

K 线规格（bar_spec）：
- "1-DAY"：Webull 日线。
- "5-MINUTE"：订阅 Webull 1 分钟线，在策略里按 5 分钟时间桶合成。不用 Nautilus 的定时器合成，
  因为实盘轮询拿到 1 分钟线会晚几秒，定时器已经把那 5 分钟收掉了，迟到的 1 分钟线会被算进下一根。
  这里以"桶内最后一分钟的 K 线到达"作为收线信号，回测与模拟盘逻辑完全一致。
- "1-MINUTE"：Webull 1 分钟线。
"""

from __future__ import annotations

import json
import math
from collections import deque
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model import Bar, BarType, Currency, OrderSide, Quantity, TimeInForce
from nautilus_trader.trading import Strategy

from wbquant.adapter.bars import VENUE_NAME, bar_type, instrument_id

USD = Currency.from_str("USD")
ET = ZoneInfo("America/New_York")
MIN_NS = 60 * 1_000_000_000
EXEC_AFTER = time(9, 35)  # next_open 模式：订单在这个美东时间之后执行（开盘前 5 分钟价格跳动大）
WARMUP_TIMEOUT_NS = 5 * 60 * 1_000_000_000  # 预热数据迟迟不来时，最多等 5 分钟就开始用实时 K 线
MARK_EVERY_NS = 60 * 1_000_000_000  # 模拟盘估值（mark.json）最多每分钟写一次；成交后立即写


@dataclass(frozen=True)
class Candle:
    ts: int  # K 线结束时间（UTC 纳秒）
    open: float
    high: float
    low: float
    close: float
    volume: float

    @property
    def et(self) -> datetime:
        return datetime.fromtimestamp(self.ts / 1e9, ET)


def candle_of(bar: Bar) -> Candle:
    return Candle(
        bar.ts_event,
        bar.open.as_double(),
        bar.high.as_double(),
        bar.low.as_double(),
        bar.close.as_double(),
        bar.volume.as_double(),
    )


def strategy_bar_type(symbol: str, spec: str, venue: str = VENUE_NAME) -> BarType:
    """策略要订阅（以及预热时向 Webull 请求）的 K 线：日线策略要日线，分钟级策略一律要 1 分钟线。"""
    if spec == "1-DAY":
        return bar_type(symbol, 1, "DAY", venue)
    if spec in ("1-MINUTE", "5-MINUTE"):
        return bar_type(symbol, 1, "MINUTE", venue)
    raise ValueError(f"unsupported bar spec {spec}")


source_bar_type = strategy_bar_type  # 旧名字，回测脚本用来从数据目录取 K 线


class MinuteAggregator:
    """把 1 分钟线合成 N 分钟线。桶以结束时间对齐：9:35 收的那根含 9:31~9:35 结束的 1 分钟线。
    桶内最后一分钟的 K 线到达就立即收线；如果那一分钟没有成交（没有 K 线），等下一桶的第一根到达时补收。"""

    def __init__(self, minutes: int) -> None:
        self.bucket_ns = minutes * MIN_NS
        self.group: list[Candle] = []
        self.key: int | None = None

    def add(self, c: Candle) -> list[Candle]:
        out: list[Candle] = []
        k = math.ceil(c.ts / self.bucket_ns) * self.bucket_ns
        if self.key is not None and k != self.key and self.group:
            out.append(_merge(self.group, self.key))
            self.group = []
        self.key = k
        self.group.append(c)
        if c.ts == k:
            out.append(_merge(self.group, k))
            self.group, self.key = [], None
        return out


def aggregate_minutes(candles: list[Candle], minutes: int) -> list[Candle]:
    """一次性合成（测试与分析用）；最后一个没走完的桶也会输出。"""
    agg = MinuteAggregator(minutes)
    out = [c5 for c in candles for c5 in agg.add(c)]
    if agg.group:
        out.append(_merge(agg.group, agg.key))
    return out


def _merge(group: list[Candle], ts: int) -> Candle:
    return Candle(
        ts, group[0].open, max(c.high for c in group), min(c.low for c in group), group[-1].close,
        sum(c.volume for c in group),
    )


class AgentConfig(StrategyConfig):
    def __init__(
        self,
        *,
        agent: str,
        symbols: list[str],
        bar_spec: str = "1-DAY",
        venue: str = VENUE_NAME,
        alloc: float = 0.95,
        warmup: int = 0,
        record_dir: str | None = None,
        rebalance_band: float = 0.02,
        execute: str = "on_bar",
        params: dict | None = None,
        **_kwargs,
    ) -> None:
        super().__init__()
        self.agent = agent
        self.symbols = list(symbols)
        self.bar_spec = bar_spec
        self.venue = venue  # 模拟盘里每个 agent 一个虚拟交易所，账户互相隔离
        self.alloc = alloc
        self.warmup = warmup  # 启动时预热的 K 线根数（按 bar_spec 计），0 = 不预热（回测用）
        self.record_dir = record_dir
        self.rebalance_band = rebalance_band  # 仓位偏离不足净值的这个比例就不调
        # 何时执行决策：
        #   on_bar    = 决策后立刻下单（回测默认：按决策 K 线收盘价成交）
        #   next_open = 日线策略在模拟盘用：收盘后拿到日线才决策，订单留到下个交易日 9:35 ET 之后，
        #               随第一根 1 分钟线成交（接近开盘价，真实可做到）；同时用 1 分钟线给持仓估值
        self.execute = execute
        self.params = dict(params or {})


def _encode(v):
    if isinstance(v, set):
        return {"__set__": sorted(v)}
    if hasattr(v, "isoformat") and not isinstance(v, str):
        return {"__date__": v.isoformat()}
    if isinstance(v, dict):
        return {k: _encode(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_encode(x) for x in v]
    return v


def _decode(v):
    if isinstance(v, dict):
        if "__set__" in v:
            return set(v["__set__"])
        if "__date__" in v:
            from datetime import date  # noqa: PLC0415

            return date.fromisoformat(v["__date__"])
        return {k: _decode(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_decode(x) for x in v]
    return v


class PortfolioAgent(Strategy):
    # 模拟盘里跨进程保存的决策状态（属性名）。子类追加自己的，例如调仓计数、当前选中的股票。
    # 指标（均线、RSI 等）不存：启动时由历史 K 线预热重建。
    # _last_decided：最近一次决策用的是哪天的收盘（ET 日期），启动时据此补做漏掉的收盘决定
    STATE_ATTRS: tuple[str, ...] = ("_deferred", "_deferred_day", "_last_decided")

    def __init__(self, config: AgentConfig) -> None:
        super().__init__(config)
        self.cfg = config
        self.p = config.params
        self.last_close: dict[str, float] = {}
        self.equity_curve: list[tuple[int, float]] = []
        self.n_decisions = 0
        self.n_skipped = 0
        self.n_rejected = 0
        self._open_sells: set[str] = set()
        self._buy_weights: dict[str, float] | None = None
        self._pending_ts: int | None = None
        self._seen: set[str] = set()
        self._expected: set[str] = set(config.symbols)
        self._decided_ts: int | None = None
        # exec_lag：决策延后几次再执行（敏感性测试用：1 = 用上一根 K 线的信号、在下一根收盘成交）
        self._lag = int(self.p.get("exec_lag", 0))
        self._queue: deque = deque()
        self._iid = {s: instrument_id(s, config.venue) for s in config.symbols}
        self._sym_of = {str(v): k for k, v in self._iid.items()}
        self._sub_bt = {s: strategy_bar_type(s, config.bar_spec, config.venue) for s in config.symbols}
        self._minute_bt = {s: strategy_bar_type(s, "1-MINUTE", config.venue) for s in config.symbols}
        self._agg = {s: MinuteAggregator(5) for s in config.symbols} if config.bar_spec == "5-MINUTE" else {}
        self._deferred: dict[str, float] | None = None
        self._deferred_day = None
        self._last_decided = None
        # 模拟盘启动顺序：历史预热的回应可能晚于第一批实时 K 线。预热完成前，实时 K 线先存起来，
        # 预热处理完再按顺序补上；同一时间戳的 K 线只处理一次（订阅时会往回补几分钟）。
        self._warmed: set[str] = set() if config.warmup else set(config.symbols)
        self._early: dict[str, list[Bar]] = {}
        self._last_ts: dict[str, int] = {}
        self._start_ns = 0
        self._mark_ts = -MARK_EVERY_NS
        self._mark_failed = False
        self._daily_close: dict[str, dict] = {}  # 日线 agent：每只股票最近几天的收盘价 {日期: 收盘}，用来给估值附上昨收

    # ---------- 子类实现 ----------
    def update(self, sym: str, c: Candle) -> None:  # pragma: no cover - 子类覆盖
        pass

    def decide(self, ts: int) -> dict[str, float] | None:  # pragma: no cover - 子类覆盖
        return None

    def after_warmup(self) -> None:
        """预热结束后调用：子类可清掉预热期间产生的"假想持仓"状态。"""

    # ---------- 生命周期 ----------
    def on_start(self) -> None:
        self._start_ns = self.clock.timestamp_ns()
        sp = self._state_path()
        # 日线 next_open agent：预热完检查最后一根已收盘日线有没有决定过，没有就补做一次，见 _catch_up_decision
        self._catch_up = bool(self.cfg.warmup) and sp is not None \
            and self.cfg.execute == "next_open" and self.cfg.bar_spec == "1-DAY"
        self.load_state()
        for sym in self.cfg.symbols:
            if self.cfg.warmup:
                n = self.cfg.warmup * (5 if self.cfg.bar_spec == "5-MINUTE" else 1)
                self.request_bars(self._sub_bt[sym], limit=n)
            self.subscribe_bars(self._sub_bt[sym])
            if self.cfg.execute == "next_open" and self.cfg.bar_spec == "1-DAY":
                self.subscribe_bars(self._minute_bt[sym])

    def on_historical_bars(self, bars) -> None:
        """预热：只更新指标，不下单。"""
        if not bars:
            return
        sym = self._sym_of.get(str(bars[0].bar_type.instrument_id))
        if sym is None:
            return
        n = 0
        for b in bars:
            if not self._is_new(sym, b.ts_event):
                continue
            for c in self._decision_candles(sym, candle_of(b)):
                self.update(sym, c)
                n += 1
            self.last_close[sym] = b.close.as_double()
            self._note_daily_close(sym, b.ts_event, self.last_close[sym])
        self.after_warmup()
        self.log.info(f"[{self.cfg.agent}] warm-up {sym}: {len(bars)} bars -> {n} decision bars")
        self._finish_warmup(sym)

    def _finish_warmup(self, sym: str) -> None:
        self._warmed.add(sym)
        for b in self._early.pop(sym, []):
            self.on_bar(b)
        if getattr(self, "_catch_up", False) and self._warmed >= set(self.cfg.symbols):
            self._catch_up = False
            self._catch_up_decision()
        if self._warmed >= set(self.cfg.symbols) and self._last_ts:
            self._mark(max(self._last_ts.values()), force=True)  # 预热完先按最近收盘价估一次值

    def _catch_up_decision(self) -> None:
        """预热完，如果最后一根已收盘的日线（例如上一个交易日收盘）还没做过决定，就补做一次，按 next_open
        规则在之后第一个 9:35 ET 执行。两种情况会用到：
        - 第一次启动（从没决定过）：第一天开盘后就能建仓，不用等到当天收盘再到下一个交易日；
        - 上次会话结束前没等到当天日线（Webull 日线可能晚于 16:20 ET 才出）：下次启动时补上，否则这一天的决定会被跳过。
        口径和回测一致：收盘决定、下一个交易日开盘成交。决定后立即保存状态，以后重启不会重复。
        旧的 state.json 没有 _last_decided 时，用 _deferred_day（最近一次有调仓指令的收盘日）代替。
        出错只记录、不影响运行（最坏情况就是回到"等下一个收盘再决定"）。"""
        try:
            ts = max(self._last_ts.values(), default=None)
            if ts is None:
                return
            day = datetime.fromtimestamp(ts / 1e9, ET).date()
            last = self._last_decided if self._last_decided is not None else self._deferred_day
            if last is not None and day <= last:
                return  # 这根收盘已经决定过
            self._run_decision(ts)
            self.save_state()
            kind = "first start" if last is None else f"catch-up (last decided {last})"
            self.log.warning(f"[{self.cfg.agent}] {kind}: decided on {day} close, executes after 09:35 ET")
        except Exception as exc:  # noqa: BLE001
            self.log.error(f"[{self.cfg.agent}] catch-up decision failed, waiting for next close instead: {exc!r}")

    def _is_new(self, sym: str, ts: int) -> bool:
        if ts <= self._last_ts.get(sym, -1):
            return False
        self._last_ts[sym] = ts
        return True

    def _decision_candles(self, sym: str, c: Candle) -> list[Candle]:
        if self.cfg.bar_spec == "5-MINUTE":
            return self._agg[sym].add(c)
        return [c]

    def on_bar(self, bar: Bar) -> None:
        sym = self._sym_of.get(str(bar.bar_type.instrument_id))
        if sym is None:
            return
        c = candle_of(bar)
        if bar.bar_type != self._sub_bt[sym]:
            self._on_price_bar(sym, c)  # 日线策略的 1 分钟线：只用来估值和执行挂起的订单
            self._mark(c.ts)
            return
        if sym not in self._warmed:
            if self.clock.timestamp_ns() - self._start_ns < WARMUP_TIMEOUT_NS:
                self._early.setdefault(sym, []).append(bar)
                return
            self.log.warning(f"[{self.cfg.agent}] warm-up for {sym} timed out; using live bars only")
            self._finish_warmup(sym)
        if not self._is_new(sym, c.ts):
            return
        self.last_close[sym] = c.close
        self._note_daily_close(sym, c.ts, c.close)
        for dc in self._decision_candles(sym, c):
            self._on_decision_candle(sym, dc)
        self._mark(c.ts)

    def _on_decision_candle(self, sym: str, c: Candle) -> None:
        if self._pending_ts is not None and c.ts > self._pending_ts:
            if self._decided_ts != self._pending_ts:
                self._run_decision(self._pending_ts)  # 有股票缺这根 K 线（停牌等），晚一步决策
            self._expected = set(self._seen) or self._expected
            self._seen = set()
        if self._pending_ts is None or c.ts >= self._pending_ts:
            self._pending_ts = c.ts
        self.update(sym, c)
        self._seen.add(sym)
        if self._seen >= self._expected and self._decided_ts != c.ts:
            self._run_decision(c.ts)

    def _on_price_bar(self, sym: str, c: Candle) -> None:
        self.last_close[sym] = c.close
        if self._deferred is None:
            return
        t = c.et
        if t.date() > self._deferred_day and t.time() >= EXEC_AFTER:
            weights, self._deferred = self._deferred, None
            self.rebalance(weights)
            self.save_state()

    def _run_decision(self, ts: int) -> None:
        self._decided_ts = ts
        self._last_decided = datetime.fromtimestamp(ts / 1e9, ET).date()
        weights = self.decide(ts)
        if self._lag:
            self._queue.append(weights)
            weights = self._queue.popleft() if len(self._queue) > self._lag else None
        if weights is not None:
            self.n_decisions += 1
            if self.cfg.execute == "next_open":
                self._deferred = weights
                self._deferred_day = datetime.fromtimestamp(ts / 1e9, ET).date()
                self._write("decision", ts=ts, weights={k: round(v, 4) for k, v in weights.items() if v})
            else:
                self.rebalance(weights)
        eq = self.equity()
        self.equity_curve.append((ts, eq))
        self._write("equity", ts=ts, equity=round(eq, 2), cash=round(self.cash(), 2), positions=self.positions())
        self.save_state()

    # ---------- 模拟盘估值（引擎负责；仪表盘只读 mark.json 显示） ----------
    def _note_daily_close(self, sym: str, ts: int, close: float) -> None:
        if self.cfg.bar_spec != "1-DAY":
            return
        closes = self._daily_close.setdefault(sym, {})
        closes[datetime.fromtimestamp(ts / 1e9, ET).date()] = close
        for d in sorted(closes)[:-3]:
            del closes[d]

    def _close_before(self, sym: str, day) -> float | None:
        """day 之前最近一个交易日的收盘价（只有日线 agent 知道；分钟级 agent 返回 None）。"""
        before = [d for d in self._daily_close.get(sym, {}) if d < day]
        return self._daily_close[sym][max(before)] if before else None

    def _mark(self, ts: int, force: bool = False) -> None:
        """按引擎收到的最新价（1 分钟线收盘价；预热后是最近一根日线收盘价）给本 agent 估值，
        覆盖写 <record_dir>/mark.json：净值、现金、每只持仓的数量/价格/市值/昨收，以及本 agent 所有股票的最新价。
        只在模拟盘写（回测没有 record_dir）。最多每分钟一次，成交后立即写。出错只记一次日志，不影响交易。"""
        if not self.cfg.record_dir or (not force and ts < self._mark_ts + MARK_EVERY_NS):
            return
        try:
            if self.portfolio.account(self._iid[self.cfg.symbols[0]].venue) is None:
                return  # 账户还没建好（刚启动），现金读出来是 0，不能估
            held = self.positions()
            if any(not self.last_close.get(s) for s in held):
                return  # 有持仓还没有价格（刚启动），等价格到了再估
            self._mark_ts = max(ts, self._mark_ts)
            day = datetime.fromtimestamp(ts / 1e9, ET).date()
            cash = self.cash()
            positions = {}
            for s, q in held.items():
                px = self.last_close[s]
                positions[s] = {"qty": q, "price": round(px, 4), "value": round(q * px, 2), "prev_close": self._close_before(s, day)}
            prices = {s: [round(px, 4), self._close_before(s, day)] for s, px in self.last_close.items() if px}
            row = {
                "kind": "mark", "agent": self.cfg.agent,
                "time_et": datetime.fromtimestamp(ts / 1e9, ET).isoformat(), "ts": ts,
                "equity": round(cash + sum(q * self.last_close[s] for s, q in held.items()), 2),
                "cash": round(cash, 2), "positions": positions, "prices": prices,
            }
            path = Path(self.cfg.record_dir) / "mark.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
            tmp.replace(path)
        except Exception as exc:  # noqa: BLE001
            if not self._mark_failed:
                self._mark_failed = True
                self.log.error(f"[{self.cfg.agent}] writing mark.json failed (valuation only, trading unaffected): {exc!r}")

    # ---------- 账户 ----------
    def cash(self) -> float:
        account = self.portfolio.account(self._iid[self.cfg.symbols[0]].venue)  # 本 agent 自己的虚拟交易所
        bal = account.balance_total(USD) if account is not None else None
        return float(bal.as_double()) if bal is not None else 0.0

    def qty(self, sym: str) -> int:
        return int(self.portfolio.net_position(self._iid[sym]))

    def positions(self) -> dict[str, int]:
        return {s: q for s in self.cfg.symbols if (q := self.qty(s))}

    def equity(self) -> float:
        return self.cash() + sum(q * self.last_close.get(s, 0.0) for s, q in self.positions().items())

    # ---------- 调仓 ----------
    # 现金账户里卖出的钱要等成交后才能用，所以分两步：先发卖单；卖单全部结束（成交/拒绝/撤销）后再按最新现金发买单。
    def rebalance(self, weights: dict[str, float]) -> None:
        if self._open_sells or self._buy_weights is not None:
            self.n_skipped += 1  # 上一轮调仓还没走完，这一轮跳过
            return
        sells = [(s, d) for s, d in self._plan(weights) if d < 0]
        if not sells:
            self._submit_buys(weights)
            return
        self._buy_weights = weights
        for sym, delta in sells:
            self._open_sells.add(self._market(sym, delta))

    def _plan(self, weights: dict[str, float]) -> list[tuple[str, int]]:
        eq = self.equity()
        budget = eq * self.cfg.alloc
        total_w = sum(max(0.0, w) for w in weights.values())
        scale = 1.0 / total_w if total_w > 1.0 else 1.0  # 权重和超过 1 时按比例缩小
        orders: list[tuple[str, int]] = []
        for sym in self.cfg.symbols:
            price = self.last_close.get(sym)
            if not price:
                continue
            w = max(0.0, weights.get(sym, 0.0)) * scale
            target = math.floor(budget * w / price)
            cur = self.qty(sym)
            delta = target - cur
            if delta == 0:
                continue
            # 容差：已有仓位且目标也非零时，偏离小于净值的 band 就不动
            if cur and target and abs(delta) * price < self.cfg.rebalance_band * eq:
                continue
            orders.append((sym, delta))
        return orders

    def _submit_buys(self, weights: dict[str, float]) -> None:
        self._buy_weights = None
        buys = [(s, d) for s, d in self._plan(weights) if d > 0]
        cash = self.cash()
        for sym, delta in buys:
            # 现金不够时按可用现金缩量（成本按 0.1% 留余量）
            price = self.last_close[sym]
            delta = min(delta, math.floor(cash / (price * 1.001)))
            if delta <= 0:
                continue
            cash -= delta * price * 1.001
            self._market(sym, delta)

    def _sell_done(self, client_order_id) -> None:
        key = str(client_order_id)
        if key not in self._open_sells:
            return
        order = self.cache.order(client_order_id)
        if order is not None and not order.is_closed:
            return  # 部分成交，等剩下的
        self._open_sells.discard(key)
        if not self._open_sells and self._buy_weights is not None:
            self._submit_buys(self._buy_weights)

    def _market(self, sym: str, delta: int) -> str:
        order = self.order_factory.market(
            instrument_id=self._iid[sym],
            order_side=OrderSide.BUY if delta > 0 else OrderSide.SELL,
            quantity=Quantity.from_int(abs(delta)),
            time_in_force=TimeInForce.DAY,
        )
        self.submit_order(order)
        return str(order.client_order_id)

    def on_order_filled(self, event) -> None:
        self._write(
            "fill",
            ts=event.ts_event,
            symbol=str(event.instrument_id.symbol),
            side=str(event.order_side).split(".")[-1],
            qty=int(event.last_qty.as_double()),
            price=event.last_px.as_double(),
            commission=event.commission.as_double() if event.commission is not None else 0.0,
        )
        self._sell_done(event.client_order_id)
        self._mark(event.ts_event, force=True)

    def _order_failed(self, kind: str, event) -> None:
        self.n_rejected += 1
        self.log.warning(f"[{self.cfg.agent}] order {kind}: {event}")
        # 注意：字段不能叫 kind（_write 的第一个参数已占用），否则这里报错、_sell_done 不执行，先卖后买会卡住（2026-12-12 修）
        self._write("reject", ts=event.ts_event, event=kind, reason=str(getattr(event, "reason", event)))
        self._sell_done(event.client_order_id)

    def on_order_rejected(self, event) -> None:
        self._order_failed("rejected", event)

    def on_order_denied(self, event) -> None:
        self._order_failed("denied", event)

    def on_order_canceled(self, event) -> None:
        self._sell_done(event.client_order_id)

    def on_order_expired(self, event) -> None:
        self._sell_done(event.client_order_id)

    # ---------- 决策状态（只在模拟盘保存） ----------
    def _state_path(self) -> Path | None:
        return Path(self.cfg.record_dir) / "state.json" if self.cfg.record_dir else None

    def save_state(self) -> None:
        path = self._state_path()
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {a: _encode(getattr(self, a)) for a in self.STATE_ATTRS}
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        tmp.replace(path)

    def load_state(self) -> None:
        path = self._state_path()
        if path is None or not path.exists():
            return
        data = json.loads(path.read_text(encoding="utf-8"))
        for a in self.STATE_ATTRS:
            if a in data:
                setattr(self, a, _decode(data[a]))
        self.log.info(f"[{self.cfg.agent}] restored state: {sorted(data)}")

    # ---------- 记录（只在模拟盘写文件） ----------
    def _write(self, kind: str, **row) -> None:
        if not self.cfg.record_dir:
            return
        d = Path(self.cfg.record_dir)
        d.mkdir(parents=True, exist_ok=True)
        row = {"kind": kind, "agent": self.cfg.agent, "time_et": datetime.fromtimestamp(row["ts"] / 1e9, ET).isoformat(), **row}
        with (d / f"{kind}.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
