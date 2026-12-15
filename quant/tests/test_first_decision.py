"""启动预热后补做漏掉的收盘决定（第一次启动，或上次会话没等到当天日线）。不联网，用替身对象直接调用逻辑。"""

import json
from datetime import date, datetime, time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from wbquant.strategies.portfolio import PortfolioAgent

ET = ZoneInfo("America/New_York")


def close_ns(d: date) -> int:
    """日线的 ts_event：当天 16:00 ET。"""
    return int(datetime.combine(d, time(16, 0), tzinfo=ET).timestamp() * 1e9)


THU, FRI = date(2026, 12, 10), date(2026, 12, 11)


def make(catch_up=True, last_decided=None, deferred_day=None, newest=FRI):
    calls = {"decide": [], "save": 0, "warn": [], "mark": []}
    ns = SimpleNamespace(
        _warmed=set(), _early={}, _catch_up=catch_up,
        _mark=lambda ts, force=False: calls["mark"].append((ts, force)),
        _last_ts={"A": close_ns(THU), "B": close_ns(newest)},
        _last_decided=last_decided, _deferred_day=deferred_day,
        cfg=SimpleNamespace(symbols=["A", "B"], agent="t"),
        on_bar=lambda b: None,
        _run_decision=lambda ts: calls["decide"].append(ts),
        save_state=lambda: calls.__setitem__("save", calls["save"] + 1),
        log=SimpleNamespace(warning=lambda m: calls["warn"].append(m), error=lambda m: calls["warn"].append("ERR " + m)),
    )
    ns._catch_up_decision = lambda: PortfolioAgent._catch_up_decision(ns)
    return ns, calls


def warm_all(ns):
    PortfolioAgent._finish_warmup(ns, "A")
    PortfolioAgent._finish_warmup(ns, "B")


def test_first_start_decides_once_after_all_symbols_warmed_on_newest_close():
    ns, calls = make()
    PortfolioAgent._finish_warmup(ns, "A")
    assert calls["decide"] == []  # B 还没预热完，不决定
    PortfolioAgent._finish_warmup(ns, "B")
    assert calls["decide"] == [close_ns(FRI)] and calls["save"] == 1 and ns._catch_up is False
    assert "first start" in calls["warn"][0]
    assert calls["mark"] == [(close_ns(FRI), True)]  # 预热完按最近收盘估一次值
    PortfolioAgent._finish_warmup(ns, "B")  # 预热超时等路径再次调用：不重复
    assert calls["decide"] == [close_ns(FRI)]


def test_missed_close_is_decided_on_restart():
    """周五会话结束前没等到周五日线：周一预热读到周五日线，补做周五收盘的决定。"""
    ns, calls = make(last_decided=THU)
    warm_all(ns)
    assert calls["decide"] == [close_ns(FRI)] and calls["save"] == 1
    assert "catch-up (last decided 2026-12-10)" in calls["warn"][0]


def test_old_state_without_last_decided_falls_back_to_deferred_day():
    ns, calls = make(last_decided=None, deferred_day=THU)
    warm_all(ns)
    assert calls["decide"] == [close_ns(FRI)]


def test_already_decided_close_is_not_decided_again():
    for kw in ({"last_decided": FRI}, {"last_decided": None, "deferred_day": FRI}, {"last_decided": FRI, "newest": THU}):
        ns, calls = make(**kw)
        warm_all(ns)
        assert calls["decide"] == [] and calls["save"] == 0, kw


def test_not_eligible_means_no_extra_decision():
    ns, calls = make(catch_up=False)
    warm_all(ns)
    assert calls["decide"] == [] and calls["save"] == 0


def test_failure_is_logged_not_raised():
    ns, calls = make()
    ns._run_decision = lambda ts: (_ for _ in ()).throw(RuntimeError("boom"))
    warm_all(ns)
    assert any(m.startswith("ERR") for m in calls["warn"])


def test_run_decision_records_last_decided_day():
    rows = []
    ns = SimpleNamespace(
        _decided_ts=None, _last_decided=None, _lag=0, n_decisions=0, equity_curve=[],
        _deferred=None, _deferred_day=None,
        cfg=SimpleNamespace(execute="next_open"),
        decide=lambda ts: {"A": 1.0},
        _write=lambda kind, **r: rows.append(kind),
        equity=lambda: 100_000.0, cash=lambda: 100_000.0, positions=lambda: {},
        save_state=lambda: None,
    )
    PortfolioAgent._run_decision(ns, close_ns(FRI))
    assert ns._last_decided == FRI and ns._deferred_day == FRI and ns._deferred == {"A": 1.0}
    assert rows == ["decision", "equity"]


def test_last_decided_survives_state_file(tmp_path):
    saved = SimpleNamespace(STATE_ATTRS=PortfolioAgent.STATE_ATTRS, _deferred=None, _deferred_day=THU, _last_decided=FRI,
                            _state_path=lambda: tmp_path / "state.json")
    PortfolioAgent.save_state(saved)
    assert json.loads((tmp_path / "state.json").read_text())["_last_decided"] == {"__date__": "2026-12-11"}
    loaded = SimpleNamespace(STATE_ATTRS=PortfolioAgent.STATE_ATTRS, _deferred=None, _deferred_day=None, _last_decided=None,
                             _state_path=lambda: tmp_path / "state.json", cfg=SimpleNamespace(agent="t"),
                             log=SimpleNamespace(info=lambda m: None))
    PortfolioAgent.load_state(loaded)
    assert loaded._last_decided == FRI and loaded._deferred_day == THU
