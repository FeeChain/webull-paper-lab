"""从净值曲线计算常用指标。所有 agent 都先转成"每个交易日收盘净值"，口径一致。"""

from __future__ import annotations

import math
from datetime import date, datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def to_daily(curve: list[tuple[int, float]]) -> list[tuple[date, float]]:
    """按美东日期取每天最后一个净值。"""
    out: dict[date, float] = {}
    for ts, v in curve:
        out[datetime.fromtimestamp(ts / 1e9, ET).date()] = v
    return sorted(out.items())


def window(daily: list[tuple[date, float]], start: date | None = None, end: date | None = None):
    return [(d, v) for d, v in daily if (start is None or d >= start) and (end is None or d <= end)]


def summarize_daily(daily: list[tuple[date, float]], start_value: float | None = None) -> dict:
    """daily：[(日期, 收盘净值)]。start_value 为空时以第一天净值为起点（用于截取区间后重新起算）。"""
    if len(daily) < 2:
        return {}
    values = [v for _, v in daily]
    base = start_value if start_value is not None else values[0]
    rets = [values[i] / values[i - 1] - 1 for i in range(1, len(values)) if values[i - 1] > 0]
    days = (daily[-1][0] - daily[0][0]).days
    years = days / 365.25
    total = values[-1] / base - 1
    cagr = (values[-1] / base) ** (1 / years) - 1 if years > 0.2 and values[-1] > 0 else float("nan")
    peak, mdd = base, 0.0
    for v in values:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)
    mean = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)) if len(rets) > 1 else 0.0
    return {
        "start": daily[0][0].isoformat(),
        "end": daily[-1][0].isoformat(),
        "final_equity": values[-1],
        "total_return": total,
        "cagr": cagr,
        "max_drawdown": mdd,
        "sharpe": mean / sd * math.sqrt(252) if sd > 0 else float("nan"),
        "volatility": sd * math.sqrt(252),
    }


def summarize(curve: list[tuple[int, float]], start_cash: float, periods_per_year: float = 252) -> dict:
    """兼容旧脚本：逐根 K 线净值 → 指标（按日汇总后计算）。"""
    s = summarize_daily(to_daily(curve), start_value=start_cash)
    if s:
        s["years"] = (datetime.fromisoformat(s["end"]) - datetime.fromisoformat(s["start"])).days / 365.25
    return s
