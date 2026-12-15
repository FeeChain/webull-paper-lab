"""K 线翻译与历史翻页的离线测试。"""

from datetime import datetime, timedelta, timezone

from wbquant.adapter.bars import ET, bar_type, close_time, make_equity, to_bar, to_ns, webull_spec
from wbquant.adapter.data import fetch_history, settled_tail
from wbquant.webull_md import RawBar, parse_time


def raw(t: str, c: str = "100.00") -> RawBar:
    return RawBar("AAPL", parse_time(t), c, c, c, c, "1000", "RTH")


def test_minute_bar_close_time_is_start_plus_one_minute():
    # 2026-12-10 15:59 ET 开始的那根，结束于 16:00 ET
    rb = raw("2026-12-10T20:59:00.000+0000")
    assert close_time(rb.time, timedelta(minutes=1)).astimezone(ET).strftime("%H:%M") == "16:00"


def test_daily_bar_close_time_is_1600_et_same_day():
    rb = raw("2026-12-10T05:00:00.000+0000")  # Webull 日线：当天 00:00 ET
    ct = close_time(rb.time, None).astimezone(ET)
    assert (ct.date().isoformat(), ct.strftime("%H:%M")) == ("2026-12-10", "16:00")


def test_daily_bar_close_time_in_summer_time():
    rb = raw("2026-07-10T04:00:00.000+0000")  # 夏令时 00:00 ET = 04:00 UTC
    ct = close_time(rb.time, None).astimezone(ET)
    assert (ct.date().isoformat(), ct.strftime("%H:%M")) == ("2026-07-10", "16:00")


def test_to_bar_rounds_to_cents_and_sets_ts_event():
    eq = make_equity("AAPL")
    bt = bar_type("AAPL")
    b = to_bar(raw("2026-12-10T20:59:00.000+0000", "341.425000"), bt, eq, timedelta(minutes=1))
    assert str(b.close) in ("341.43", "341.42")
    assert b.ts_event == to_ns(datetime(2026, 12, 10, 21, 0, tzinfo=timezone.utc))


def test_webull_spec_mapping():
    assert webull_spec(bar_type("SPY", 1, "MINUTE")) == ("SPY", "M1", timedelta(minutes=1))
    assert webull_spec(bar_type("SPY", 1, "DAY"))[:2] == ("SPY", "D")


class FakeMD:
    """模拟 Webull：总共 2500 根分钟线，每次最多返回 1200 根（从 end_ms 往前）。"""

    def __init__(self):
        start = datetime(2026, 12, 1, 14, 30, tzinfo=timezone.utc)
        self.all = [RawBar("SPY", start + timedelta(minutes=i), "1", "1", "1", "1", "1", "RTH") for i in range(2500)]
        self.calls = 0

    def get_bars(self, symbols, category, timespan, count, start_ms, end_ms):
        self.calls += 1
        rows = [b for b in self.all if end_ms is None or b.time.timestamp() * 1000 <= end_ms]
        return {"SPY": rows[-count:]}


def test_fetch_history_pages_backwards_without_gaps_or_duplicates():
    md = FakeMD()
    bars = fetch_history(md, "SPY", "M1", timedelta(minutes=1), None, None, None)
    assert len(bars) == 2500
    assert [b.time for b in bars] == [b.time for b in md.all]
    assert md.calls == 3


def test_fetch_history_respects_limit():
    md = FakeMD()
    bars = fetch_history(md, "SPY", "M1", timedelta(minutes=1), None, None, 100)
    assert len(bars) == 100 and bars[-1].time == md.all[-1].time


def test_warmup_of_one_daily_bar_skips_todays_unfinished_bar():
    # 周一美东 08:28：Webull 如果把今天还没收盘的日线也发过来，warmup=1 仍要拿到上周五那根
    days = [raw("2026-12-10T05:00:00.000+0000", "1"), raw("2026-12-11T05:00:00.000+0000", "2"),
            raw("2026-12-14T05:00:00.000+0000", "3")]
    now_ns = to_ns(datetime(2026, 12, 14, 13, 28, tzinfo=timezone.utc))
    got = settled_tail(days, None, now_ns, 1)
    assert [b.close for b in got] == ["2"]
    assert [b.close for b in settled_tail(days, None, now_ns, None)] == ["1", "2"]
    # 收盘并过了 10 分钟以后，今天那根才算
    after = to_ns(datetime(2026, 12, 14, 21, 11, tzinfo=timezone.utc))
    assert [b.close for b in settled_tail(days, None, after, 1)] == ["3"]


def test_settled_tail_drops_unfinished_minute_bar_before_taking_limit():
    bars = [raw(f"2026-12-14T15:0{i}:00.000+0000", str(i)) for i in range(5)]
    now_ns = to_ns(datetime(2026, 12, 14, 15, 4, 30, tzinfo=timezone.utc))  # 15:04 那根还没走完
    assert [b.close for b in settled_tail(bars, timedelta(minutes=1), now_ns, 2)] == ["2", "3"]
