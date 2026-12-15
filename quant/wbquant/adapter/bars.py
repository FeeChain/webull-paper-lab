"""把 Webull 的 K 线翻译成 Nautilus 的标准对象：合约定义 Equity 与 K 线 Bar。

时间口径（已用 2026-12-11 的真实返回核对）：
- 分钟线：Webull 的 time 是这根 K 线的开始时间（常规时段最后一根是 15:59 ET）。
  Nautilus 约定 ts_event 是 K 线结束时间，所以加上 K 线长度。
- 日线：Webull 的 time 是交易日 00:00 ET。我们把 ts_event 设为当天 16:00 ET（收盘），
  避免回测时在开盘前就"看到"当天的收盘价。
- 价格：日线及以上是前复权，分钟线不复权（Webull 官方说明）。
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from nautilus_trader.model import Bar, BarType, Currency, Equity, InstrumentId, Price, Quantity, Symbol

from wbquant.webull_md import RawBar

VENUE_NAME = "WEBULL"
ET = ZoneInfo("America/New_York")
NS = 1_000_000_000

# Nautilus 的 K 线规格 -> (Webull timespan, K 线长度)
SPEC_TO_WEBULL = {
    (1, "MINUTE"): ("M1", timedelta(minutes=1)),
    (5, "MINUTE"): ("M5", timedelta(minutes=5)),
    (15, "MINUTE"): ("M15", timedelta(minutes=15)),
    (30, "MINUTE"): ("M30", timedelta(minutes=30)),
    (1, "HOUR"): ("M60", timedelta(hours=1)),
    (1, "DAY"): ("D", None),
}


def instrument_id(symbol: str, venue: str = VENUE_NAME) -> InstrumentId:
    """venue 默认 WEBULL。模拟盘里每个 agent 有自己的虚拟交易所（如 NVDA.MOMENTUM_AI），
    行情相同，但订单和账户互相隔离。"""
    return InstrumentId.from_str(f"{symbol}.{venue}")


def make_equity(symbol: str, ts_ns: int = 0, venue: str = VENUE_NAME) -> Equity:
    return Equity(
        instrument_id=instrument_id(symbol, venue),
        raw_symbol=Symbol(symbol),
        currency=Currency.from_str("USD"),
        price_precision=2,
        price_increment=Price.from_str("0.01"),
        lot_size=Quantity.from_int(1),
        ts_event=ts_ns,
        ts_init=ts_ns,
    )


def bar_type(symbol: str, step: int = 1, aggregation: str = "MINUTE", venue: str = VENUE_NAME) -> BarType:
    return BarType.from_str(f"{symbol}.{venue}-{step}-{aggregation}-LAST-EXTERNAL")


def webull_spec(bt: BarType) -> tuple[str, str, timedelta | None]:
    """BarType -> (symbol, Webull timespan, K 线长度)。不支持的规格直接报错。"""
    spec = bt.spec
    key = (spec.step, str(spec.aggregation).split(".")[-1].upper())
    if key not in SPEC_TO_WEBULL:
        raise ValueError(f"unsupported bar spec for Webull: {bt}")
    timespan, length = SPEC_TO_WEBULL[key]
    return str(bt.instrument_id.symbol), timespan, length


def close_time(raw_time: datetime, length: timedelta | None) -> datetime:
    """K 线结束时间（UTC 感知）。日线取当天 16:00 ET。"""
    if length is None:
        d = raw_time.astimezone(ET).date()
        return datetime.combine(d, time(16, 0), tzinfo=ET)
    return raw_time + length


def to_ns(dt: datetime) -> int:
    return int(dt.timestamp() * NS)


FIXED_BARS: list[tuple[str, str]] = []  # 被修正过的 K 线（symbol, time），供下载脚本汇报


def to_bar(raw: RawBar, bt: BarType, instrument: Equity, length: timedelta | None, ts_init: int | None = None) -> Bar:
    ts_event = to_ns(close_time(raw.time, length))
    o, h, l, c = (float(raw.open), float(raw.high), float(raw.low), float(raw.close))
    # Webull 偶有最高/最低价与开收盘价矛盾的 K 线（实测 PLTR 日线出现 low > open），按四价取极值修正
    hi, lo = max(o, h, l, c), min(o, h, l, c)
    if hi != h or lo != l:
        FIXED_BARS.append((raw.symbol, raw.time.isoformat()))
    return Bar(
        bar_type=bt,
        open=instrument.make_price(o),
        high=instrument.make_price(hi),
        low=instrument.make_price(lo),
        close=instrument.make_price(c),
        volume=instrument.make_qty(float(raw.volume)),
        ts_event=ts_event,
        ts_init=ts_init if ts_init is not None else ts_event,
    )
