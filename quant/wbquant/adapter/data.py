"""Webull 行情接入：Nautilus 的自定义 DataClient。

- 合约：InstrumentProvider 按股票池生成 Equity（不访问网络）。
- 实时 K 线：每分钟轮询一次 Webull 分钟线，只推送已经走完的 K 线，按时间去重。
- 历史 K 线：按 end_time 往前翻页（每次最多 1200 根），用于策略预热。
- 不实现任何下单相关的东西；执行端用 Nautilus 自带的 Sandbox 模拟撮合。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import override

from nautilus_trader import live
from nautilus_trader.live.clients import DataClientFactory, MarketDataClient
from nautilus_trader.live.providers import InstrumentProvider
from nautilus_trader.model import BarType, InstrumentId, Venue

from wbquant.adapter.bars import VENUE_NAME, close_time, make_equity, to_bar, to_ns, webull_spec
from wbquant.universe import UNIVERSE, category_of
from wbquant.webull_md import MAX_BARS_PER_REQUEST, WebullMarketData

VENUE = Venue(VENUE_NAME)
POLL_OFFSET_S = 4  # 每分钟过 4 秒再取，给 Webull 收尾上一根 K 线的时间
NS = 1_000_000_000
DAILY_SETTLE_NS = 10 * 60 * NS  # 日线收盘（16:00 ET）后再等 10 分钟才推送，等收盘集合竞价等数据落定
# 订阅时往回补几分钟/一天的 K 线，避免"历史预热结束"到"开始订阅"之间漏掉 K 线；重复的由策略按时间去重
SUBSCRIBE_BACKFILL_NS = {"minute": 3 * 60 * NS, "daily": 24 * 3600 * NS}
HISTORY_CACHE_NS = 10 * 60 * NS  # 预热用的历史 K 线缓存 10 分钟


def is_settled(ts_event: int, length, now_ns: int) -> bool:
    """K 线是否已经走完并可以使用。日线要多等 DAILY_SETTLE_NS。"""
    return ts_event + (DAILY_SETTLE_NS if length is None else 0) <= now_ns


def settled_tail(raw: list, length, now_ns: int, limit: int | None) -> list:
    """先去掉没走完的 K 线，再取最后 limit 根。顺序不能反：最后一根可能是今天还没收盘的日线，
    先取最后 1 根再过滤就会变成空的（warmup=1 的 agent 因此拿不到预热数据）。"""
    ok = [rb for rb in raw if is_settled(to_ns(close_time(rb.time, length)), length, now_ns)]
    return ok[-limit:] if limit else ok


class WebullInstrumentProvider(InstrumentProvider):
    """instruments：要加载的 (股票代码, 虚拟交易所) 列表；默认是整个股票池、交易所 WEBULL。
    模拟盘里每个 agent 有自己的虚拟交易所，同一只股票会以 NVDA.MOMENTUM_AI、NVDA.TREND_AI 等身份各加载一份。"""

    def __init__(self, config=None, instruments: list[tuple[str, str]] | None = None) -> None:
        super().__init__(config)
        self._wanted = instruments or [(s, VENUE_NAME) for s in UNIVERSE]

    @override
    async def load_all_async(self, filters: dict | None = None) -> None:
        for sym, venue in self._wanted:
            self.add(make_equity(sym, venue=venue))

    @override
    async def load_ids_async(self, instrument_ids: list[InstrumentId], filters: dict | None = None) -> None:
        for iid in instrument_ids:
            self.add(make_equity(str(iid.symbol), venue=str(iid.venue)))

    @override
    async def load_async(self, instrument_id: InstrumentId, filters: dict | None = None) -> None:
        self.add(make_equity(str(instrument_id.symbol), venue=str(instrument_id.venue)))


class WebullDataClient(MarketDataClient):
    def __init__(self, *, md: WebullMarketData | None = None, prices=None, **kwargs) -> None:
        super().__init__(**kwargs)
        self._md = md or WebullMarketData()
        self._prices = prices  # PriceBook：本机模拟执行端按这里的最新收盘价成交
        self._subs: dict[BarType, int] = {}  # bar_type -> 最近推送的 ts_event
        self._poll_task = None
        self._hist_cache: dict[tuple[str, str], tuple[int, list]] = {}
        self._hist_lock = asyncio.Lock()

    # ---------- 生命周期 ----------
    async def _connect(self) -> None:
        await self.instrument_provider.initialize()
        for instrument in self.instrument_provider.list_all():
            self._handle_instrument(instrument)

    async def _disconnect(self) -> None:
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except (asyncio.CancelledError, Exception):
                pass
            self._poll_task = None

    # ---------- 实时 K 线（轮询） ----------
    @override
    async def _subscribe_bars(self, command: live.SubscribeBars) -> None:
        now_ns = self.clock.timestamp_ns()
        for bt in command.bar_types:
            _, _, length = webull_spec(bt)  # 不支持的规格在这里报错
            back = SUBSCRIBE_BACKFILL_NS["daily" if length is None else "minute"]
            self._subs.setdefault(bt, now_ns - back)
        if self._poll_task is None:
            self._poll_task = self.create_task(self._poll_loop(), "webull-bar-poll")

    @override
    async def _unsubscribe_bars(self, command: live.UnsubscribeBars) -> None:
        for bt in command.bar_types:
            self._subs.pop(bt, None)

    async def _poll_loop(self) -> None:
        while True:
            now = datetime.now(timezone.utc)
            await asyncio.sleep(60 - now.second - now.microsecond / 1e6 + POLL_OFFSET_S)
            try:
                await self.poll_once()
            except Exception as exc:  # 记录后继续下一分钟
                self._log(f"poll failed: {exc}")

    async def poll_once(self) -> int:
        """取一次最新 K 线并推送新完成的部分，返回推送的根数。"""
        groups: dict[tuple[str, str], list[BarType]] = {}
        for bt in list(self._subs):
            sym, timespan, _ = webull_spec(bt)
            groups.setdefault((category_of(sym), timespan), []).append(bt)
        now_ns = self.clock.timestamp_ns()
        pushed = 0
        for (category, timespan), bts in groups.items():
            symbols = [str(bt.instrument_id.symbol) for bt in bts]
            raw = await asyncio.to_thread(self._md.get_bars, symbols, category, timespan, 5)
            for bt in bts:
                sym, _, length = webull_spec(bt)
                instrument = self.cache.instrument(bt.instrument_id)
                last = self._subs.get(bt)
                if instrument is None or last is None:
                    continue
                for rb in raw.get(sym, []):
                    ts_event = to_ns(close_time(rb.time, length))
                    if ts_event <= last or not is_settled(ts_event, length, now_ns):
                        continue  # 已推送过，或还没走完
                    bar = to_bar(rb, bt, instrument, length, ts_init=now_ns)
                    if self._prices is not None:
                        self._prices.update(sym, ts_event, bar.close.as_double())  # 先更新价格，策略收到 K 线时下单才能成交
                    self._handle_data(bar)
                    self._subs[bt] = last = ts_event
                    pushed += 1
        return pushed

    # ---------- 历史 K 线 ----------
    @override
    async def _request_bars(self, request: live.RequestBars) -> None:
        bt = request.bar_type
        sym, timespan, length = webull_spec(bt)
        instrument = self.cache.instrument(bt.instrument_id) or make_equity(sym, venue=str(bt.instrument_id.venue))
        # 多取 1 根：最后一根可能还没走完，过滤掉以后仍然够 limit 根
        bars = await self._history(sym, timespan, length, request.start_ns, request.end_ns, request.limit + 1 if request.limit else None)
        now_ns = self.clock.timestamp_ns()
        data = [to_bar(rb, bt, instrument, length) for rb in settled_tail(bars, length, now_ns, request.limit)]
        if self._prices is not None and data:
            self._prices.update(sym, data[-1].ts_event, data[-1].close.as_double())
        self._handle_response(
            live.BarsResponse(
                client_id=self.client_id,
                bar_type=bt,
                data=data,
                correlation_id=request.request_id,
                ts_init=now_ns,
                start=request.start_ns,
                end=request.end_ns,
                params=request.params,
            )
        )

    async def _history(self, sym: str, timespan: str, length, start_ns, end_ns, limit) -> list:
        """取历史 K 线。多个 agent 预热同一只股票时只向 Webull 请求一次：
        "截至现在"的请求结果缓存 HISTORY_CACHE_NS，之后的请求如果根数够就直接切片。
        Webull 每页最多 1200 根，所以缓存里至少有一整页，日线预热基本都能命中。"""
        if end_ns is not None or start_ns is not None:
            return await asyncio.to_thread(fetch_history, self._md, sym, timespan, length, start_ns, end_ns, limit)
        async with self._hist_lock:  # 串行，后到的请求才能用上先到的缓存
            key = (sym, timespan)
            now_ns = self.clock.timestamp_ns()
            hit = self._hist_cache.get(key)
            if hit and now_ns - hit[0] < HISTORY_CACHE_NS and (limit is None or len(hit[1]) >= limit):
                bars = hit[1]
            else:
                want = max(limit or 0, MAX_BARS_PER_REQUEST)
                bars = await asyncio.to_thread(fetch_history, self._md, sym, timespan, length, None, None, want)
                self._hist_cache[key] = (now_ns, bars)
        return bars[-limit:] if limit else list(bars)

    def _log(self, msg: str) -> None:
        print(f"[WebullDataClient] {msg}", flush=True)


def fetch_history(md: WebullMarketData, symbol: str, timespan: str, length, start_ns, end_ns, limit) -> list:
    """往前翻页取历史 K 线，返回从旧到新、按时间去重后的 RawBar 列表。"""
    category = category_of(symbol)
    end_ms = end_ns // 1_000_000 if end_ns else None
    start_ms = start_ns // 1_000_000 if start_ns else None
    want = limit or None
    got: dict = {}
    # 只用 end_time 往前翻页（每页取截止时间之前最近的 1200 根），起点在本地过滤。
    while True:
        page = md.get_bars([symbol], category, timespan, MAX_BARS_PER_REQUEST, None, end_ms).get(symbol, [])
        new = [b for b in page if b.time not in got]
        for b in new:
            got[b.time] = b
        if not new or len(page) < MAX_BARS_PER_REQUEST:
            break
        if want and len(got) >= want:
            break
        oldest = min(b.time for b in page)
        end_ms = int(oldest.timestamp() * 1000) - 1
        if start_ms and end_ms <= start_ms:
            break
    bars = sorted(got.values(), key=lambda b: b.time)
    if start_ns:
        bars = [b for b in bars if to_ns(b.time) >= start_ns]
    if want:
        bars = bars[-want:]
    return bars


class WebullDataClientFactory(DataClientFactory):
    def __init__(self, md: WebullMarketData | None = None, instruments: list[tuple[str, str]] | None = None, prices=None) -> None:
        self._md = md
        self._instruments = instruments
        self._prices = prices

    def create(self, *, name, config, cache, clock) -> WebullDataClient:
        return WebullDataClient(
            md=self._md,
            prices=self._prices,
            name=name,
            config=config,
            cache=cache,
            clock=clock,
            venue=VENUE,
            instrument_provider=WebullInstrumentProvider(config.instrument_provider, self._instruments),
        )
