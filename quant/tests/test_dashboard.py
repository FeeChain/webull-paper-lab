"""仪表盘的离线测试：不联网、不查行情（Quotes 不启动后台线程）。"""

import http.client
import importlib.util
import json
import threading
from pathlib import Path

import pytest

QUANT_DIR = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("dashboard", QUANT_DIR / "scripts" / "dashboard.py")
dashboard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dashboard)


def write_book(book: Path) -> None:
    (book / "ledgers").mkdir(parents=True)
    (book / "ledgers" / "trend_ai.json").write_text(json.dumps({
        "start_cash": 100000, "cash": 50000.0, "fees": 1.5, "n_fills": 2,
        "positions": {"NVDA": {"qty": 100, "avg_px": 200.0}, "AMD": {"qty": 0, "avg_px": 0}},
    }))
    rec = book / "trend_ai"
    rec.mkdir()
    rec.joinpath("equity.jsonl").write_text(
        '{"kind":"equity","time_et":"2026-12-09T16:00:00-05:00","equity":100000}\n'
        '{"kind":"equity","time_et":"2026-12-10T16:00:00-05:00","equity":101000}\n'
        '{"kind":"equity","time_et":"2026-12-10T16:00:00-05:00","eq'  # 正在写的半行：要忽略
    )
    rec.joinpath("fill.jsonl").write_text(
        '{"kind":"fill","time_et":"2026-12-11T09:35:00-05:00","symbol":"NVDA","side":"BUY","qty":100,"price":200.0,"commission":4.0}\n'
        '{"kind":"fill","time_et":"2026-12-10T09:35:00-05:00","symbol":"AMD","side":"SELL","qty":10,"price":100.0,"commission":0.2}\n'
    )


def test_agent_state_marks_positions_to_latest_quote(tmp_path):
    write_book(tmp_path)
    q = dashboard.Quotes()
    q.prices = {"NVDA": {"price": 210.0, "pre_close": 205.0}}
    a = dashboard.agent_state(tmp_path, "trend_ai", q, "2026-12-11")
    assert a["started"] is True
    assert a["equity"] == pytest.approx(50000 + 100 * 210)
    assert a["total_return"] == pytest.approx(71000 / 100000 - 1)
    assert a["day_pnl"] == pytest.approx(100 * 5)
    assert [p["symbol"] for p in a["positions"]] == ["NVDA"]  # 0 股的不算持仓
    assert a["positions"][0]["pnl"] == pytest.approx(1000)
    assert len(a["fills_today"]) == 1 and a["fills_today"][0]["symbol"] == "NVDA"
    # 曲线：前两天各取最后一条 + 现在的估值；半行被忽略
    assert [round(v) for _, v in a["curve"]] == [100000, 101000, 71000]
    assert a["group"] == "AI 与行业 ETF"


def test_agent_state_without_quote_uses_last_fill_then_cost(tmp_path):
    write_book(tmp_path)
    a = dashboard.agent_state(tmp_path, "trend_ai", dashboard.Quotes(), "2026-12-11")
    assert a["equity"] == pytest.approx(50000 + 100 * 200)  # 没有成交价 → 成本价
    assert a["positions"][0]["quoted"] is False and a["positions"][0]["px_source"] == "成本价"
    assert a["day_pnl"] == pytest.approx(70000 - 101000)  # 现在的估值 − 昨天最后一条净值
    fill_px = dashboard.last_fill_prices(tmp_path)
    assert fill_px == {"NVDA": 200.0, "AMD": 100.0}
    b = dashboard.agent_state(tmp_path, "trend_ai", dashboard.Quotes(), "2026-12-11", fill_px={"NVDA": 205.0})
    assert b["equity"] == pytest.approx(50000 + 100 * 205) and b["positions"][0]["px_source"] == "成交价"


def test_dashboard_does_not_touch_webull_by_default(monkeypatch):
    """默认不查行情：不能创建 WebullMarketData（会读 key、共用 token），以免影响模拟盘。"""
    import sys

    monkeypatch.setattr(sys, "argv", ["dashboard.py", "--port", "0"])
    started = []
    monkeypatch.setattr(dashboard.Quotes, "start", lambda self: started.append(1))
    monkeypatch.setattr(dashboard, "make_server", lambda app, port: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        dashboard.main()
    assert started == []


def test_agent_that_never_ran_shows_start_cash(tmp_path):
    a = dashboard.agent_state(tmp_path, "benchmark", dashboard.Quotes(), "2026-12-11")
    assert a["started"] is False and a["equity"] == 100000 and a["positions"] == []


def test_groups_cover_every_agent():
    groups = {n: dashboard.group_of(n) for n in dashboard.AGENT_SPECS}
    assert groups["benchmark"] == "基准" and groups["bench_health"] == "基准"
    assert groups["meanrev"] == "日内" and groups["mom_energy"] == "其他行业"
    assert set(groups.values()) <= {"基准", "AI 与行业 ETF", "其他行业", "日内"}


def test_quotes_skip_when_live_ui_is_open(monkeypatch):
    q = dashboard.Quotes()
    q.want({"SPY"})
    monkeypatch.setattr(dashboard, "live_active", lambda: True)
    q.refresh()  # 如果去查行情会因为没有 _md / key 而出错
    assert "暂停" in q.note and q._md is None


def test_page_panels_name_real_agents():
    """页面小图里写死的 agent 名字必须都存在（模拟盘或回测配置里），否则那张小图会悄悄消失。"""
    import re
    import tomllib

    html = (QUANT_DIR / "scripts" / "dashboard.html").read_text(encoding="utf-8")
    known = set(dashboard.AGENT_SPECS)
    for cfg in ("agents_candidates.toml", "agents_swing.toml"):
        known |= set(tomllib.loads((QUANT_DIR / cfg).read_text(encoding="utf-8"))["agents"])
    for const in ("PANELS", "CAND_PANELS", "SWING_PANELS"):
        start = html.index(f"const {const} = [")
        names = re.findall(r'"([a-z_]+)"', html[start: html.index("];", start)])
        assert names and set(names) <= known, const


@pytest.fixture
def server(tmp_path, monkeypatch):
    write_book(tmp_path / "t")
    monkeypatch.setattr(dashboard, "PAPER_DIR", tmp_path)
    app = dashboard.App("t")
    srv = dashboard.make_server(app, 0)
    port = srv.server_address[1]
    # make_server 用传入的端口拼允许的 Host；端口 0 时手动用真实端口再建一次
    srv.server_close()
    srv = dashboard.make_server(app, port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield port
    srv.shutdown()
    srv.server_close()


def get(port, path, host=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("GET", path, headers={"Host": host or f"127.0.0.1:{port}"})
    r = c.getresponse()
    return r.status, r.read()


def test_server_serves_page_and_state(server):
    status, body = get(server, "/")
    assert status == 200 and "模拟盘仪表盘".encode() in body
    assert get(server, "/?book=t")[0] == 200
    assert get(server, "/api/state?book=..%2Fx")[0] == 404
    status, body = get(server, "/api/state")
    d = json.loads(body)
    assert status == 200 and len(d["agents"]) == len(dashboard.AGENT_SPECS)
    assert {"daemon", "live_ui", "errors_today"} <= set(d["system"])


def test_server_rejects_foreign_host_and_writes(server):
    assert get(server, "/", host="evil.example:80")[0] == 403
    c = http.client.HTTPConnection("127.0.0.1", server, timeout=10)
    c.request("POST", "/api/state", body=b"{}", headers={"Host": f"127.0.0.1:{server}"})
    assert c.getresponse().status == 501  # 没有任何写接口


def test_dashboard_is_not_started_by_the_paper_service():
    """仪表盘和模拟盘是两个独立服务：模拟盘服务脚本里不能再启动仪表盘。"""
    paper = (QUANT_DIR / "scripts" / "daemon_service.sh").read_text(encoding="utf-8")
    dash = (QUANT_DIR / "scripts" / "dashboard_service.sh").read_text(encoding="utf-8")
    assert "dashboard.py" not in paper
    assert "paper_daemon" not in dash and "run_agents_paper" not in dash
    assert "--quotes" not in dash  # 服务默认不连 Webull


def write_mark(book: Path, agent: str, cash: float, positions: dict, prices: dict, t="2026-12-11T10:00:00-05:00", ts=1):
    (book / agent).mkdir(parents=True, exist_ok=True)
    equity = cash + sum(p["qty"] * p["price"] for p in positions.values())
    (book / agent / "mark.json").write_text(json.dumps({
        "kind": "mark", "agent": agent, "time_et": t, "ts": ts, "equity": round(equity, 2), "cash": cash,
        "positions": positions, "prices": prices}))


def test_engine_mark_is_shown_as_is_when_it_matches_the_ledger(tmp_path):
    """估值是引擎的事：mark.json 和账本对得上，就直接显示引擎算的净值和价格。"""
    write_book(tmp_path)
    write_mark(tmp_path, "trend_ai", 50000.0, {"NVDA": {"qty": 100, "price": 212.5, "prev_close": 205.0}},
               {"NVDA": [212.5, 205.0]})
    a = dashboard.agent_state(tmp_path, "trend_ai", dashboard.Quotes(), "2026-12-11",
                              fill_px={"NVDA": 200.0}, book_px=dashboard.mark_prices(tmp_path))
    assert a["equity"] == pytest.approx(50000 + 100 * 212.5)
    p = a["positions"][0]
    assert p["price"] == 212.5 and p["px_source"] == "引擎估值" and p["quoted"] is True
    assert a["day_pnl"] == pytest.approx(71250 - 101000)  # 按净值：现在 − 昨天最后一条


def test_stale_mark_uses_engine_prices_times_ledger_quantities(tmp_path):
    write_book(tmp_path)
    # 引擎估值时还没买 NVDA（现金 100000、空仓）：对不上账本 → 用引擎最新价 × 账本数量
    write_mark(tmp_path, "trend_ai", 100000.0, {}, {"NVDA": [211.0, 205.0]})
    a = dashboard.agent_state(tmp_path, "trend_ai", dashboard.Quotes(), "2026-12-11",
                              fill_px={"NVDA": 200.0}, book_px=dashboard.mark_prices(tmp_path))
    assert a["equity"] == pytest.approx(50000 + 100 * 211.0) and a["positions"][0]["px_source"] == "引擎估值"


def test_mark_prices_take_newest_price_and_keep_prev_close(tmp_path):
    write_mark(tmp_path, "benchmark", 0.0, {}, {"SPY": [705.0, 703.5]}, ts=1)
    write_mark(tmp_path, "orb", 0.0, {}, {"SPY": [706.0, None]}, t="2026-12-11T10:05:00-05:00", ts=2)
    px = dashboard.mark_prices(tmp_path)
    assert px["SPY"]["price"] == 706.0 and px["SPY"]["prev_close"] == 703.5


def test_state_lists_agents_the_engine_runs_including_candidates(tmp_path, monkeypatch):
    book = tmp_path / "t"
    write_book(book)
    (book / "meta.json").write_text(json.dumps({"agents": {
        "trend_ai": {"venue": "TREND_AI"},
        "volmgd_ai": {"venue": "VOLMGD_AI", "label": "AI股·波动率管理", "strategy": "VolManaged", "group": "候选做法", "bar_spec": "1-DAY"},
    }}))
    write_mark(book, "trend_ai", 50000.0, {"NVDA": {"qty": 100, "price": 212.5, "prev_close": 205.0}}, {"NVDA": [212.5, 205.0]})
    write_mark(book, "benchmark", 0.0, {}, {"SPY": [705.29, 703.50]})
    monkeypatch.setattr(dashboard, "PAPER_DIR", tmp_path)
    st = dashboard.App("t").state()
    by = {a["agent"]: a for a in st["agents"]}
    assert set(by) == {"trend_ai", "volmgd_ai"}
    assert by["volmgd_ai"]["group"] == "候选做法" and by["volmgd_ai"]["label"] == "AI股·波动率管理"
    assert by["volmgd_ai"]["started"] is False and by["volmgd_ai"]["equity"] == 100000
    assert st["quotes"]["valued_by"] == "engine" and st["quotes"]["as_of"] == "12-11 10:00"
    assert st["quotes"]["spy_day"] == pytest.approx(705.29 / 703.50 - 1)
