"""模拟盘估值 mark.json：由引擎按最新价算净值，仪表盘只显示。不联网，用替身对象直接调用逻辑。"""

import json
from datetime import date, datetime, time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from wbquant.strategies.portfolio import MARK_EVERY_NS, PortfolioAgent

ET = ZoneInfo("America/New_York")


def ns_at(d: date, hh: int, mm: int) -> int:
    return int(datetime.combine(d, time(hh, mm), tzinfo=ET).timestamp() * 1e9)


THU, FRI, MON = date(2026, 12, 10), date(2026, 12, 11), date(2026, 12, 14)


def make(tmp_path, bar_spec="1-DAY", account=True, held=None, last_close=None):
    errors = []
    ns = SimpleNamespace(
        cfg=SimpleNamespace(record_dir=str(tmp_path), agent="t", symbols=["SPY", "QQQ"], bar_spec=bar_spec),
        _iid={"SPY": SimpleNamespace(venue="T")},
        portfolio=SimpleNamespace(account=lambda v: object() if account else None),
        positions=lambda: dict(held if held is not None else {"SPY": 10}),
        cash=lambda: 1000.0,
        last_close=dict(last_close if last_close is not None else {"SPY": 705.29, "QQQ": 640.57}),
        _mark_ts=-MARK_EVERY_NS, _mark_failed=False, _daily_close={},
        log=SimpleNamespace(error=lambda m: errors.append(m)),
    )
    ns._close_before = lambda s, d: PortfolioAgent._close_before(ns, s, d)
    ns._note_daily_close = lambda s, ts, c: PortfolioAgent._note_daily_close(ns, s, ts, c)
    ns._mark = lambda ts, force=False: PortfolioAgent._mark(ns, ts, force)
    return ns, errors


def read(tmp_path):
    return json.loads((tmp_path / "mark.json").read_text())


def test_mark_values_positions_at_latest_price_with_prev_close(tmp_path):
    ns, errors = make(tmp_path)
    ns._note_daily_close("SPY", ns_at(THU, 16, 0), 703.50)
    ns._note_daily_close("SPY", ns_at(FRI, 16, 0), 705.29)
    ns._mark(ns_at(MON, 10, 0))
    m = read(tmp_path)
    assert m["equity"] == round(1000 + 10 * 705.29, 2) and m["cash"] == 1000.0
    assert m["positions"] == {"SPY": {"qty": 10, "price": 705.29, "value": 7052.9, "prev_close": 705.29}}
    assert m["prices"]["QQQ"] == [640.57, None] and m["time_et"].startswith("2026-12-14T10:00")
    # 周五盘中估值：昨收是周四
    ns._mark(ns_at(FRI, 15, 0), force=True)
    assert read(tmp_path)["positions"]["SPY"]["prev_close"] == 703.50
    assert errors == []


def test_mark_is_throttled_to_once_a_minute_unless_forced(tmp_path):
    ns, _ = make(tmp_path)
    t0 = ns_at(MON, 10, 0)
    ns._mark(t0)
    ns.last_close["SPY"] = 710.0
    ns._mark(t0 + 30 * 10**9)  # 30 秒后：不写
    assert read(tmp_path)["positions"]["SPY"]["price"] == 705.29
    ns._mark(t0 + 30 * 10**9, force=True)  # 成交后：立即写
    assert read(tmp_path)["positions"]["SPY"]["price"] == 710.0
    ns.last_close["SPY"] = 711.0
    ns._mark(t0 + 60 * 10**9)  # 距上次写不到 1 分钟：不写
    assert read(tmp_path)["positions"]["SPY"]["price"] == 710.0
    ns._mark(t0 + 90 * 10**9)
    assert read(tmp_path)["positions"]["SPY"]["price"] == 711.0


def test_no_mark_without_account_or_price_or_record_dir(tmp_path):
    for kw in ({"account": False}, {"last_close": {"QQQ": 640.0}}):
        ns, _ = make(tmp_path, **kw)
        ns._mark(ns_at(MON, 10, 0))
        assert not (tmp_path / "mark.json").exists(), kw
    ns, _ = make(tmp_path)
    ns.cfg.record_dir = None  # 回测
    ns._mark(ns_at(MON, 10, 0))
    assert not (tmp_path / "mark.json").exists()


def test_mark_failure_is_logged_once_and_not_raised(tmp_path):
    ns, errors = make(tmp_path)
    ns.cash = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    ns._mark(ns_at(MON, 10, 0))
    ns._mark(ns_at(MON, 10, 5))
    assert len(errors) == 1 and "trading unaffected" in errors[0]


def test_intraday_agent_has_no_prev_close_and_daily_closes_are_trimmed(tmp_path):
    ns, _ = make(tmp_path, bar_spec="5-MINUTE")
    ns._note_daily_close("SPY", ns_at(THU, 16, 0), 703.5)
    assert ns._daily_close == {}
    ns, _ = make(tmp_path)
    for d in (date(2026, 12, 8), date(2026, 12, 9), THU, FRI):
        ns._note_daily_close("SPY", ns_at(d, 16, 0), 700.0)
    assert sorted(ns._daily_close["SPY"]) == [date(2026, 12, 9), THU, FRI]


def test_rejected_order_is_logged_and_releases_pending_buys(tmp_path):
    """被拒的单要记下来，并且照样调用 _sell_done（否则先卖后买会一直等这笔卖单）。
    2026-12-12 发现：记录时把 kind 传了两次，处理函数报错，_sell_done 没被调用。"""
    done, warnings = [], []
    ns = SimpleNamespace(
        n_rejected=0,
        cfg=SimpleNamespace(record_dir=str(tmp_path), agent="t"),
        log=SimpleNamespace(warning=lambda m: warnings.append(m)),
        _sell_done=lambda oid: done.append(oid),
    )
    ns._write = lambda kind, **row: PortfolioAgent._write(ns, kind, **row)
    event = SimpleNamespace(ts_event=ns_at(FRI, 9, 36), client_order_id="O-1", reason="CUM_NOTIONAL_EXCEEDS_FREE_BALANCE")
    PortfolioAgent._order_failed(ns, "denied", event)
    assert ns.n_rejected == 1 and done == ["O-1"]
    row = json.loads((tmp_path / "reject.jsonl").read_text())
    assert row["kind"] == "reject" and row["event"] == "denied" and row["reason"] == "CUM_NOTIONAL_EXCEEDS_FREE_BALANCE"
