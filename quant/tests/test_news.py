"""新闻解释员：解析、触发规则、记录（不联网、不调用 Gemini）。"""

import json

import pytest

from wbquant.news import explainer, gemini
from wbquant.news.explainer import Row, calls_today, detect_events, explain, render_markdown
from wbquant.news.gemini import GeminiResult, extract_json, parse_response


def test_extract_json_handles_fences_and_braces_in_strings():
    text = '说明\n```json\n{"a": "x}y", "b": {"c": [1, 2]}}\n```\n后记 {"z": 1}'
    assert extract_json(text) == {"a": "x}y", "b": {"c": [1, 2]}}
    with pytest.raises(ValueError):
        extract_json("没有 JSON")


def test_parse_response_skips_thoughts_and_collects_sources():
    payload = {
        "candidates": [{
            "content": {"parts": [{"text": "思考", "thought": True}, {"text": '{"ok": 1}'}]},
            "groundingMetadata": {"webSearchQueries": ["fed"], "groundingChunks": [{"web": {"title": "AP", "uri": "https://x"}}]},
        }],
        "usageMetadata": {"totalTokenCount": 10},
        "modelVersion": "m-1",
    }
    r = parse_response(payload, "m", 1.0)
    assert r.text == '{"ok": 1}' and r.sources == [{"title": "AP", "uri": "https://x"}] and r.model == "m-1"
    with pytest.raises(gemini.GeminiError):
        parse_response({"promptFeedback": {"blockReason": "SAFETY"}}, "m", 1.0)


def _rows(spy=-0.03, n_down=9, n_up=1, extra=()):
    rows = [Row("SPY", "指数ETF", "SPY", 100, 100, 100, spy), Row("SMH", "指数ETF", "SPY", 100, 100, 100, -0.05)]
    names = ["NVDA", "AMD", "MU", "TSM", "ASML", "QCOM", "ARM", "MRVL", "INTC", "AVGO"]
    for i, s in enumerate(names[: n_down + n_up]):
        chg = -0.04 if i < n_down else 0.01
        rows.append(Row(s, "AI/半导体", "SMH", 100, 100, 100, chg, chg + 0.05))
    return rows + list(extra)


def test_broad_move_needs_breadth_and_spy():
    keys = [e["key"] for e in detect_events(_rows())]
    assert "broad_down" in keys and "single_AVGO_up" in keys  # AVGO 相对 SMH +6%
    assert "broad_down" not in [e["key"] for e in detect_events(_rows(spy=-0.005))]  # SPY 跌不到 1%
    assert "broad_down" not in [e["key"] for e in detect_events(_rows(n_down=7, n_up=3))]  # 只有 70% 下跌


class FakeClient:
    model = "fake"

    def generate(self, prompt, system=None, search=True, tag=""):
        self.prompt = prompt
        body = {"market": {"move": "大跌", "driver_type": "宏观", "explanation": "加息", "confidence": 0.9,
                           "sources": [{"title": "AP", "url": "https://ap", "published": "12-10"}]},
                "stocks": [], "unexplained": ["MU"], "summary": "总结"}
        return GeminiResult(text="```json\n" + json.dumps(body, ensure_ascii=False) + "\n```", model="fake-1", latency_s=2.0,
                            usage={"totalTokenCount": 5}, sources=[{"title": "ap.org", "uri": "https://g/redirect"}])


def test_explain_writes_records_and_counts_calls(tmp_path):
    rows = _rows()
    client = FakeClient()
    rec = explain("diary", rows, "2026-12-10", "2026-12-10 16:00", detect_events(rows), client, out_dir=tmp_path)
    assert "大盘同跌" in client.prompt and "AVGO" in client.prompt and "截至时间：2026-12-10 16:00" in client.prompt
    md = (tmp_path / "2026-12-10").glob("*-diary.md").__next__().read_text(encoding="utf-8")
    assert "加息" in md and "https://ap" in md and "https://g/redirect" in md and "没找到原因**：MU" in md
    n, seen = calls_today("2026-12-10", out_dir=tmp_path)
    assert n == 1 and {"diary", "broad_down", "single_AVGO_up"} <= seen
    assert calls_today("2026-12-11", out_dir=tmp_path) == (0, set())
    assert rec["parsed"]["market"]["driver_type"] == "宏观"


def test_unparseable_reply_is_kept_verbatim():
    md = render_markdown({"kind": "event", "session_date": "d", "as_of_et": "t", "response_text": "乱码", "model": "m", "latency_s": 1})
    assert "无法解析" in md and "乱码" in md


def test_gemini_call_log_never_contains_the_key(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "SECRET-KEY-123")
    c = gemini.GeminiClient(model="m", log_path=tmp_path / "calls.jsonl")
    c._log("t", 1.0, ok=False, error="HTTP 400")
    assert "SECRET" not in (tmp_path / "calls.jsonl").read_text(encoding="utf-8")
