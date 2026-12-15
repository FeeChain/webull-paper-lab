"""策略 agent（都是规则策略，只做多、不加杠杆）。参数集中在 AGENT_SPECS，回测与模拟盘共用。

按用户关注的行业分组（2026-12-11）：AI/半导体为主，其他行业用行业 ETF 轮动覆盖。
参数参考了公开研究（见 docs/DESIGN_DECISIONS.md 第 10 节与 quant/README.md），不是用本地回测挑出来的。
哪些 agent 运行、用什么股票和参数，写在 quant/agents.toml；这里只放策略逻辑。

| agent        | 周期   | 一句话                                                                         |
|--------------|--------|--------------------------------------------------------------------------------|
| benchmark    | 日线   | 一直持有 SPY，大盘对照组                                                       |
| bench_smh    | 日线   | 一直持有 SMH（半导体 ETF）                                                     |
| bench_ai_ew  | 日线   | AI/半导体股票池等权持有、每月再平衡——检验"挑对了股票池"本身贡献了多少         |
| momentum_ai  | 日线   | AI 股里过去半年（跳过最近一个月）最强的 3 只，每周看一次；SPY 跌破 200 日线就空仓 |
| trend_ai     | 日线   | 同一批股票，站上 100 日均线 1% 就持有、跌破 1% 就卖，等权                      |
| sector_rot   | 日线   | 11 个行业 ETF 里过去半年最强的 3 个，每月换一次                                |
| meanrev      | 5 分钟 | 10 点后短线跌过头（RSI<25）买，反弹/止损/持有满 1 小时就卖，不过夜（对照组）    |
| orb          | 5 分钟 | 开盘第一根 5 分钟线收阳且放量，向上突破它的高点就买，跌破止损或 15:55 卖        |
"""

from __future__ import annotations

import re
import tomllib
from collections import deque
from datetime import datetime, time
from pathlib import Path

from nautilus_trader.indicators import AverageTrueRange, RelativeStrengthIndex

from wbquant.adapter.bars import instrument_id
from wbquant.strategies.portfolio import ET, AgentConfig, Candle, PortfolioAgent
from wbquant import universe


class BuyAndHold(PortfolioAgent):
    """等权买入 symbols；every=0 表示买入后一直不动，every=N 表示每 N 根 K 线再平衡一次。
    还没有数据的股票（例如新上市的 ANT）在它有数据后的下一次再平衡时加入。"""

    STATE_ATTRS = PortfolioAgent.STATE_ATTRS + ("bars_seen",)

    def __init__(self, config: AgentConfig) -> None:
        super().__init__(config)
        self.every = int(self.p.get("every", 0))
        self.bars_seen = 0

    def decide(self, ts: int) -> dict[str, float] | None:
        self.bars_seen += 1
        first = self.bars_seen == 1
        if not first and (not self.every or (self.bars_seen - 1) % self.every):
            return None
        live = [s for s in self.cfg.symbols if s in self.last_close]
        return {s: 1.0 / len(live) for s in live} if live else None


class MomentumRotation(PortfolioAgent):
    """横截面动量：按过去 lookback 根日线（跳过最近 skip 根）的涨幅排名，持有前 top_k 只（涨幅需为正），
    每 every 根看一次。buffer：已持有的股票只要还在前 top_k+buffer 名就继续拿，减少换手。
    regime：如果给了（如 SPY），该标的收盘低于 regime_sma 日均线时全部空仓；它只用于判断，不参与排名。"""

    STATE_ATTRS = PortfolioAgent.STATE_ATTRS + ("bars_seen", "holding")

    def __init__(self, config: AgentConfig) -> None:
        super().__init__(config)
        self.lookback = int(self.p.get("lookback", 126))
        self.skip = int(self.p.get("skip", 21))
        self.top_k = int(self.p.get("top_k", 3))
        self.every = int(self.p.get("every", 5))
        self.buffer = int(self.p.get("buffer", 0))
        self.regime = self.p.get("regime")
        self.regime_sma = int(self.p.get("regime_sma", 200))
        self.closes = {s: deque(maxlen=self.lookback + 1) for s in config.symbols}
        self.regime_closes: deque = deque(maxlen=self.regime_sma)
        self.recent: dict[str, deque] = {s: deque(maxlen=self.skip + 1) for s in config.symbols}
        self.holding: list[str] = []
        self.bars_seen = 0

    def update(self, sym: str, c: Candle) -> None:
        if sym == self.regime:
            self.regime_closes.append(c.close)
            return
        # 用"skip 根之前"的价格算动量：recent 保存最近 skip+1 根，最老的那根才进入动量窗口
        r = self.recent[sym]
        r.append(c.close)
        if len(r) == r.maxlen:
            self.closes[sym].append(r[0])

    def risk_on(self) -> bool:
        if not self.regime:
            return True
        q = self.regime_closes
        return len(q) == q.maxlen and q[-1] > sum(q) / len(q)

    def decide(self, ts: int) -> dict[str, float] | None:
        self.bars_seen += 1
        if (self.bars_seen - 1) % self.every:
            return None
        if not self.risk_on():
            self.holding = []
            return {}
        scores = {s: q[-1] / q[0] - 1 for s, q in self.closes.items() if s != self.regime and len(q) == q.maxlen}
        if not scores:
            return None
        ranked = [s for s, r in sorted(scores.items(), key=lambda x: -x[1]) if r > 0]
        keep = [s for s in self.holding if s in ranked[: self.top_k + self.buffer]]
        picks = keep + [s for s in ranked if s not in keep]
        self.holding = picks[: self.top_k]
        return {s: 1.0 / self.top_k for s in self.holding}


class TrendFollow(PortfolioAgent):
    """时间序列趋势：收盘价高于 sma 日均线 (1+band) 时买入持有 1/N，低于 (1-band) 时卖出，中间维持原状。"""

    STATE_ATTRS = PortfolioAgent.STATE_ATTRS + ("on",)

    def __init__(self, config: AgentConfig) -> None:
        super().__init__(config)
        self.n = int(self.p.get("sma", 100))
        self.band = float(self.p.get("band", 0.01))
        self.closes = {s: deque(maxlen=self.n) for s in config.symbols}
        self.on: set[str] = set()

    def update(self, sym: str, c: Candle) -> None:
        self.closes[sym].append(c.close)

    def decide(self, ts: int) -> dict[str, float] | None:
        for s, q in self.closes.items():
            if len(q) < self.n:
                continue
            sma = sum(q) / self.n
            if q[-1] > sma * (1 + self.band):
                self.on.add(s)
            elif q[-1] < sma * (1 - self.band):
                self.on.discard(s)
        return {s: 1.0 / len(self.cfg.symbols) for s in self.on}


class _Intraday(PortfolioAgent):
    """日内策略的公共部分。每只股票各自判断是否进入新的一天（重置当天状态）；
    first_entry 之前、last_entry 之后不开新仓；flat_at 之后全部平仓。
    半日市（13:00 收盘）时到不了 flat_at，仓位会留到第二天第一根 5 分钟线卖出。"""

    def __init__(self, config: AgentConfig) -> None:
        super().__init__(config)
        self.first_entry = time.fromisoformat(self.p.get("first_entry", "09:35"))
        self.last_entry = time.fromisoformat(self.p.get("last_entry", "15:30"))
        self.flat_at = time.fromisoformat(self.p.get("flat_at", "15:50"))
        self.target: dict[str, float] = {}
        self.day: dict[str, object] = {}

    def update(self, sym: str, c: Candle) -> None:
        d = c.et.date()
        if self.day.get(sym) != d:
            self.day[sym] = d
            self.target.pop(sym, None)
            self.on_new_day(sym, c)
        self.on_candle(sym, c)

    def after_warmup(self) -> None:
        self.target = {}  # 预热期间的"信号持仓"不是真的持仓

    def on_new_day(self, sym: str, c: Candle) -> None:
        pass

    def on_candle(self, sym: str, c: Candle) -> None:  # pragma: no cover
        pass

    def can_enter(self, c: Candle) -> bool:
        return self.first_entry <= c.et.time() <= self.last_entry

    def decide(self, ts: int) -> dict[str, float] | None:
        if datetime.fromtimestamp(ts / 1e9, ET).time() >= self.flat_at:
            self.target = {}
        return dict(self.target)


class RsiMeanReversion(_Intraday):
    """5 分钟 RSI 超卖买入。退出：RSI 回到 exit 以上 / 跌破 入场价 - atr_stop×ATR / 持有满 max_bars 根。
    每只股票每天最多进场一次。公开研究里这类策略扣成本后证据最弱，这里当对照组跑。"""

    def __init__(self, config: AgentConfig) -> None:
        super().__init__(config)
        self.period = int(self.p.get("rsi", 14))
        self.entry = float(self.p.get("entry", 25))
        self.exit = float(self.p.get("exit", 55))
        self.atr_stop = float(self.p.get("atr_stop", 1.5))
        self.max_bars = int(self.p.get("max_bars", 12))
        self.rsi = {s: RelativeStrengthIndex(self.period) for s in config.symbols}
        self.atr = {s: AverageTrueRange(int(self.p.get("atr", 14))) for s in config.symbols}
        self.stop: dict[str, float] = {}
        self.held_bars: dict[str, int] = {}
        self.traded: set[str] = set()

    def on_new_day(self, sym: str, c: Candle) -> None:
        self.traded.discard(sym)

    def on_candle(self, sym: str, c: Candle) -> None:
        r, a = self.rsi[sym], self.atr[sym]
        r.update_raw(c.close)
        a.update_raw(c.high, c.low, c.close)
        if not (r.initialized and a.initialized):
            return
        n = len(self.cfg.symbols)
        if sym in self.target:
            self.held_bars[sym] += 1
            if r.value > self.exit or c.close < self.stop[sym] or self.held_bars[sym] >= self.max_bars:
                self.target.pop(sym)
        elif r.value < self.entry and sym not in self.traded and self.can_enter(c):
            self.target[sym] = 1.0 / n
            self.stop[sym] = c.close - self.atr_stop * a.value
            self.held_bars[sym] = 0
            self.traded.add(sym)


class OpeningRangeBreakout(_Intraday):
    """开盘区间突破（参考 Zarattini, Barbon & Aziz 2024 的 5 分钟 ORB，改为只做多、不加杠杆）：
    - 开盘区间 = 当天第一根 5 分钟线（9:30~9:35）；它收阴的日子不做。
    - 放量过滤：第一根 5 分钟成交量 ÷ 过去 relvol_days 天同一根的均值 ≥ relvol_min（历史不足 5 天不做）。
    - 收盘价突破区间高点时买入；止损价 = min(区间低点, 入场价 × (1 - min_stop))，收盘跌破即卖；15:55 清仓。
    - 仓位：每笔亏到止损约损失净值 risk，单只不超过 max_weight。"""

    def __init__(self, config: AgentConfig) -> None:
        super().__init__(config)
        self.relvol_days = int(self.p.get("relvol_days", 14))
        self.relvol_min = float(self.p.get("relvol_min", 1.0))
        self.min_stop = float(self.p.get("min_stop", 0.004))
        self.risk = float(self.p.get("risk", 0.01))
        self.max_weight = float(self.p.get("max_weight", 0.25))
        self.first_vol: dict[str, deque] = {s: deque(maxlen=self.relvol_days) for s in config.symbols}
        self.hi: dict[str, float] = {}
        self.lo: dict[str, float] = {}
        self.ok: set[str] = set()
        self.stop: dict[str, float] = {}
        self.traded: set[str] = set()

    def on_new_day(self, sym: str, c: Candle) -> None:
        self.hi.pop(sym, None)
        self.lo.pop(sym, None)
        self.ok.discard(sym)
        self.traded.discard(sym)

    def on_candle(self, sym: str, c: Candle) -> None:
        if sym not in self.hi:  # 当天第一根 5 分钟线 = 开盘区间
            hist = self.first_vol[sym]
            relvol = c.volume / (sum(hist) / len(hist)) if len(hist) >= 5 and sum(hist) > 0 else 0.0
            hist.append(c.volume)
            self.hi[sym], self.lo[sym] = c.high, c.low
            if c.et.time() <= time(9, 35) and c.close > c.open and relvol >= self.relvol_min:
                self.ok.add(sym)
            return
        if sym in self.target:
            if c.close < self.stop[sym]:
                self.target.pop(sym)
        elif sym in self.ok and sym not in self.traded and c.close > self.hi[sym] and self.can_enter(c):
            stop = min(self.lo[sym], c.close * (1 - self.min_stop))
            dist = (c.close - stop) / c.close
            self.target[sym] = min(self.risk / dist, self.max_weight)
            self.stop[sym] = stop
            self.traded.add(sym)


# ---------- 从 quant/agents.toml 读取 agent 定义 ----------
CONFIG_PATH = Path(__file__).resolve().parents[2] / "agents.toml"
STRATEGIES: dict[str, type] = {
    c.__name__: c for c in (BuyAndHold, MomentumRotation, TrendFollow, RsiMeanReversion, OpeningRangeBreakout)
}
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_KNOWN_KEYS = {"label", "strategy", "symbols", "bar_spec", "warmup", "alloc", "rebalance_band", "enabled", "params"}


def _expand(symbols: list[str], agent: str) -> list[str]:
    out: list[str] = []
    for s in symbols:
        if s.startswith("@"):
            group = getattr(universe, s[1:], None)
            if not isinstance(group, list):
                raise ValueError(f"agent {agent}: unknown symbol group {s}")
            out.extend(group)
        else:
            out.append(s)
    return list(dict.fromkeys(out))


def load_agent_specs(path: Path = CONFIG_PATH) -> tuple[dict[str, tuple[type, dict]], dict[str, str]]:
    """读取配置，返回 ({名字: (策略类, 配置参数)}, {名字: 中文名})。enabled = false 的不返回。"""
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    specs: dict[str, tuple[type, dict]] = {}
    labels: dict[str, str] = {}
    for name, a in data.get("agents", {}).items():
        if not _NAME_RE.match(name):
            raise ValueError(f"agent name {name!r}: use lowercase letters, digits and underscores")
        unknown = set(a) - _KNOWN_KEYS
        if unknown:
            raise ValueError(f"agent {name}: unknown keys {sorted(unknown)}")
        if a.get("strategy") not in STRATEGIES:
            raise ValueError(f"agent {name}: strategy must be one of {sorted(STRATEGIES)}")
        if not a.get("enabled", True):
            continue
        kw: dict = {
            "symbols": _expand(a["symbols"], name),
            "bar_spec": a.get("bar_spec", "1-DAY"),
            "warmup": int(a.get("warmup", 0)),
            "params": dict(a.get("params", {})),
        }
        for key in ("alloc", "rebalance_band"):
            if key in a:
                kw[key] = float(a[key])
        specs[name] = (STRATEGIES[a["strategy"]], kw)
        labels[name] = a.get("label", name)
    return specs, labels


AGENT_SPECS, AGENT_NAMES_CN = load_agent_specs()
CANDIDATES_PATH = CONFIG_PATH.with_name("agents_candidates.toml")
CANDIDATE_GROUP = "候选做法"


def add_candidates(path: Path = CANDIDATES_PATH) -> list[str]:
    """把候选策略（agents_candidates.toml，策略类在 candidates.py）登记进本进程的 AGENT_SPECS，返回它们的名字。
    模拟盘进程启动时调用（2026-12-12 用户决定加入模拟盘）；回测和回放仍用 backtest_agents.load_candidates。
    重复调用无害；名字和 agents.toml 冲突就报错。"""
    from wbquant.strategies.candidates import STRATEGIES as CANDIDATE_STRATEGIES  # noqa: PLC0415

    STRATEGIES.update(CANDIDATE_STRATEGIES)
    specs, labels = load_agent_specs(path)
    clash = sorted(n for n in specs if n in AGENT_SPECS and AGENT_SPECS[n] != specs[n])
    if clash:
        raise ValueError(f"候选配置里的名字和 agents.toml 重复：{clash}")
    AGENT_SPECS.update(specs)
    AGENT_NAMES_CN.update(labels)
    return list(specs)


def make_agent(
    name: str,
    record_dir: str | None = None,
    warmup: bool = False,
    overrides: dict | None = None,
    venue: str | None = None,
    execute: str = "on_bar",
) -> PortfolioAgent:
    """回测：make_agent(name)。模拟盘：venue=每个 agent 自己的虚拟交易所、warmup=True、
    日线 agent 用 execute="next_open"。"""
    cls, spec = AGENT_SPECS[name]
    kw = dict(spec)
    kw["params"] = {**kw.get("params", {}), **(overrides or {})}
    if not warmup:
        kw["warmup"] = 0
    if venue:
        kw["venue"] = venue
    if kw["bar_spec"] != "1-DAY":
        execute = "on_bar"
    extra = {}
    if venue:
        # 模拟盘重启时，执行端按账本报告持仓，Nautilus 把它们记为"外部持仓"；这里声明由本 agent 认领
        extra["external_order_instrument_ids"] = [instrument_id(s, venue) for s in kw["symbols"]]
    return cls(AgentConfig(agent=name, order_id_tag=name.upper(), record_dir=record_dir, execute=execute, **kw, **extra))
