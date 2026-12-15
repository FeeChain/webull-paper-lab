"""download_history.prefetch_daily：20 只一批翻页、剔掉 Webull 点名的无效代码后重试。用假行情，不发请求。"""

import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

from wbquant.webull_md import RawBar

QUANT_DIR = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("download_history", QUANT_DIR / "scripts" / "download_history.py")
dh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dh)

T0 = datetime(2021, 12, 20, 5, tzinfo=timezone.utc)
N = 1500  # 比每页 1200 根多，必须翻第二页


class FakeMD:
    def __init__(self, page_size: int = 1200):
        self.calls: list[tuple[list[str], int | None]] = []
        self.page_size = page_size

    def get_bars(self, symbols, category, timespan, count, start_ms, end_ms):
        self.calls.append((list(symbols), end_ms))
        bad = [s for s in symbols if s.startswith("BAD")]
        if bad:
            raise RuntimeError(f"HTTP Status: 417, Code: INVALID_SYMBOL, Msg: The symbols does not exist in the category. [{', '.join(bad)}].")
        out = {}
        for s in symbols:
            days = [T0 + timedelta(days=i) for i in range(N)]
            if end_ms is not None:
                days = [d for d in days if d.timestamp() * 1000 <= end_ms]
            days = days[-self.page_size :]
            out[s] = [RawBar(s, d, "1", "1", "1", "1", "100", "") for d in days]
        return out


def start_ns() -> int:
    return int(T0.timestamp() * 1e9)


def test_batch_pages_back_and_dedups(monkeypatch):
    monkeypatch.setattr(dh, "live_active", lambda: False)
    md = FakeMD()
    out = dh.prefetch_daily(md, ["AAA", "BBB"], start_ns())
    assert set(out) == {"AAA", "BBB"}
    for bars in out.values():
        assert len(bars) == N
        assert [b.time for b in bars] == sorted({b.time for b in bars})
    assert len(md.calls) == 2  # 一批两页，不是逐只


def test_invalid_symbols_are_dropped_and_batch_retried(monkeypatch):
    monkeypatch.setattr(dh, "live_active", lambda: False)
    md = FakeMD()
    out = dh.prefetch_daily(md, ["AAA", "BAD1", "BBB", "BAD2"], start_ns())
    assert set(out) == {"AAA", "BBB"}  # 无效代码不在结果里，留给逐只下载（会单独报错）
    assert md.calls[0][0] == ["AAA", "BAD1", "BBB", "BAD2"]
    assert md.calls[1][0] == ["AAA", "BBB"]


def test_batches_of_twenty(monkeypatch):
    monkeypatch.setattr(dh, "live_active", lambda: False)
    md = FakeMD(page_size=N)  # 一页取完
    syms = [f"S{i:02d}" for i in range(45)]
    out = dh.prefetch_daily(md, syms, start_ns())
    assert len(out) == 45
    assert [len(c[0]) for c in md.calls] == [20, 20, 5]


def test_stops_when_live_ui_opens(monkeypatch):
    monkeypatch.setattr(dh, "live_active", lambda: True)
    md = FakeMD()
    assert dh.prefetch_daily(md, ["AAA"], start_ns()) == {}
    assert md.calls == []


def test_research_etfs_are_etf_category_but_not_in_any_agent_universe():
    """研究用 ETF 按 ETF 分类请求，但不进默认下载名单和 agent 股票池。"""
    from wbquant.strategies.agents import AGENT_SPECS, add_candidates
    from wbquant.universe import RESEARCH_ETFS, UNIVERSE, category_of

    add_candidates()
    assert all(category_of(s) == "US_ETF" for s in RESEARCH_ETFS)
    assert category_of("NVDA") == "US_STOCK" and category_of("SPY") == "US_ETF"
    assert not set(RESEARCH_ETFS) & set(UNIVERSE)
    used = {s for _, kw in AGENT_SPECS.values() for s in kw["symbols"]}
    assert not set(RESEARCH_ETFS) & used

