"""排行榜读取 JSONL 的逻辑（不联网）。"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import leaderboard  # noqa: E402


def _write(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n{partial", encoding="utf-8")  # 末行不完整也要能读


def test_agent_row_reads_equity_fills_and_ignores_broken_last_line(tmp_path):
    d = tmp_path / "trend_ai"
    d.mkdir()
    _write(
        d / "equity.jsonl",
        [
            {"time_et": "2026-12-10T16:00:00-05:00", "equity": 100_000, "cash": 100_000, "positions": {}},
            {"time_et": "2026-12-11T16:00:00-05:00", "equity": 99_000, "cash": 5_000, "positions": {"NVDA": 10}},
            {"time_et": "2026-12-12T16:00:00-05:00", "equity": 101_000, "cash": 5_000, "positions": {"NVDA": 10}},
        ],
    )
    _write(d / "fill.jsonl", [{"commission": 1.5}, {"commission": 2.0}])
    row = leaderboard.agent_row(d)
    assert row["label"] == "AI趋势跟随"
    assert row["equity"] == 101_000 and row["fills"] == 2 and row["rejects"] == 0
    assert abs(row["total_return"] - 0.01) < 1e-12
    assert abs(row["day_return"] - (101_000 / 99_000 - 1)) < 1e-12
    assert abs(row["max_drawdown"] - (-0.01)) < 1e-12
    assert row["fees"] == 3.5


def test_agent_row_without_records(tmp_path):
    d = tmp_path / "orb"
    d.mkdir()
    row = leaderboard.agent_row(d)
    assert "equity" not in row and row["fills"] == 0
