"""候选策略：2026-12-11 调研报告的第 1–4 名（docs/STRATEGY_SURVEY_2026-12-11.md）。

先只回测（配置在 quant/agents_candidates.toml，回测时用 --config 加载），不进模拟盘；
要进模拟盘时把对应条目搬进 agents.toml，并把类登记到 agents.STRATEGIES。
只做多、不加杠杆。参数照调研报告的默认值，没有用本地回测挑。

| 策略          | 一句话                                                                              |
|---------------|-------------------------------------------------------------------------------------|
| VolManaged    | 等权持有；组合近 20 日波动高于过去一年的第 80 百分位时按比例减仓（最低 30%）         |
| InverseVol    | 等权的变体：每 21 天按 60 日波动的倒数分配权重，波动大的少分                         |
| LowVolSelect  | 每 21 天在股票池里只拿 252 日波动最低的三分之一，等权                                |
| Rsi2Pullback  | ETF 收盘在 200 日均线之上且 RSI(2) < 10 时买入，收盘站上 5 日均线卖出；最多 5 个仓位 |
| SwingBand     | 用户提出的高抛低吸：收盘高于 20 日布林带上轨卖出波段仓，跌破下轨用卖得的钱买回        |
"""

from __future__ import annotations

import math
from collections import deque

from wbquant.strategies.portfolio import AgentConfig, Candle, PortfolioAgent

ANNUAL = math.sqrt(252)


def _std(xs: list[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    m = sum(xs) / n
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))


def _quantile(sorted_xs: list[float], q: float) -> float:
    """线性插值分位数（与 numpy 默认相同）。"""
    if not sorted_xs:
        return float("nan")
    pos = (len(sorted_xs) - 1) * q
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_xs) - 1)
    return sorted_xs[lo] + (sorted_xs[hi] - sorted_xs[lo]) * (pos - lo)


def _due(bars_seen: int, every: int) -> bool:
    """第一根 K 线就建仓，之后每 every 根调整一次（与 BuyAndHold 相同的节奏）。"""
    return bars_seen == 1 or (every > 0 and (bars_seen - 1) % every == 0)


class _WithReturns(PortfolioAgent):
    """记录每只股票的日收益 (ts, r)。

    预热时历史 K 线是一只股票一只股票送进 update 的（不按日期交错），所以凡是要把各股票按日期
    对齐的计算（组合收益），都放在 decide 里按时间戳对齐后再算，不在 update 里累加。"""

    def __init__(self, config: AgentConfig) -> None:
        super().__init__(config)
        self._rets: dict[str, deque] = {s: deque(maxlen=self._keep()) for s in config.symbols}
        self._prev_close: dict[str, float] = {}

    def _keep(self) -> int:
        return 300

    def update(self, sym: str, c: Candle) -> None:
        p = self._prev_close.get(sym)
        if p:
            self._rets[sym].append((c.ts, c.close / p - 1))
        self._prev_close[sym] = c.close

    def vol(self, sym: str, n: int, min_obs: int | None = None) -> float | None:
        """最近 n 个日收益的年化波动；不足 min_obs（默认 n）个时返回 None。"""
        q = self._rets[sym]
        if len(q) < (n if min_obs is None else min_obs):
            return None
        return _std([r for _, r in list(q)[-n:]]) * ANNUAL

    def live_symbols(self) -> list[str]:
        return [s for s in self.cfg.symbols if s in self.last_close]


class VolManaged(_WithReturns):
    """条件式波动率管理（只减仓、不加杠杆），参考 Moreira & Muir 2017 与 Bongaerts 等 2020 的"条件版"。

    底仓 = 组内等权，每 every 根再平衡一次。每 check 根检查一次：组合（等权）近 window 日年化波动 σ
    若高于过去 lookback 日 σ 序列的第 pct 分位，仓位 = 中位数 ÷ σ（不低于 floor）；否则满仓。
    仓位变化不足 min_change 时不动，但回到平静期时直接恢复满仓。"""

    STATE_ATTRS = PortfolioAgent.STATE_ATTRS + ("bars_seen", "exposure")

    def __init__(self, config: AgentConfig) -> None:
        super().__init__(config)
        self.every = int(self.p.get("every", 21))
        self.check = int(self.p.get("check", 5))
        self.window = int(self.p.get("window", 20))
        self.lookback = int(self.p.get("lookback", 252))
        self.pct = float(self.p.get("pct", 0.8))
        self.floor = float(self.p.get("floor", 0.3))
        self.min_change = float(self.p.get("min_change", 0.10))
        self.bars_seen = 0
        self.exposure = 1.0

    def _keep(self) -> int:
        return int(self.p.get("lookback", 252)) + int(self.p.get("window", 20)) + 5

    def portfolio_returns(self) -> list[float]:
        """按日期对齐的等权组合日收益（当天有数据的股票取平均），按时间从旧到新。"""
        by_ts: dict[int, list[float]] = {}
        for q in self._rets.values():
            for ts, r in q:
                by_ts.setdefault(ts, []).append(r)
        return [sum(v) / len(v) for _, v in sorted(by_ts.items())]

    def target_exposure(self) -> float | None:
        """None = 历史不够，维持现状。"""
        port = self.portfolio_returns()
        need = self.window + self.lookback - 1
        if len(port) < need:
            return None
        port = port[-need:]
        sig = [_std(port[i - self.window : i]) * ANNUAL for i in range(self.window, len(port) + 1)]
        cur, hist = sig[-1], sorted(sig)
        if cur <= _quantile(hist, self.pct) or cur <= 0:
            return 1.0
        return max(self.floor, min(1.0, _quantile(hist, 0.5) / cur))

    def decide(self, ts: int) -> dict[str, float] | None:
        self.bars_seen += 1
        changed = False
        if (self.bars_seen - 1) % self.check == 0:
            t = self.target_exposure()
            if t is not None and (abs(t - self.exposure) >= self.min_change - 1e-9 or (t == 1.0 and self.exposure < 1.0)):
                changed = t != self.exposure
                self.exposure = t
        if not (changed or _due(self.bars_seen, self.every)):
            return None
        live = self.live_symbols()
        return {s: self.exposure / len(live) for s in live} if live else None


class InverseVol(_WithReturns):
    """逆波动率加权（简化风险平价）：每 every 根再平衡，权重与 window 日波动成反比。
    历史不够的股票（如新上市）按已有股票权重的中位数算；全都不够时等权。"""

    STATE_ATTRS = PortfolioAgent.STATE_ATTRS + ("bars_seen",)

    def __init__(self, config: AgentConfig) -> None:
        super().__init__(config)
        self.every = int(self.p.get("every", 21))
        self.window = int(self.p.get("window", 60))
        self.bars_seen = 0

    def _keep(self) -> int:
        return int(self.p.get("window", 60)) + 5

    def decide(self, ts: int) -> dict[str, float] | None:
        self.bars_seen += 1
        if not _due(self.bars_seen, self.every):
            return None
        live = self.live_symbols()
        if not live:
            return None
        inv = {s: 1.0 / v for s in live if (v := self.vol(s, self.window))}
        if not inv:
            return {s: 1.0 / len(live) for s in live}
        fill = _quantile(sorted(inv.values()), 0.5)
        raw = {s: inv.get(s, fill) for s in live}
        total = sum(raw.values())
        return {s: w / total for s, w in raw.items()}


class LowVolSelect(_WithReturns):
    """低波动选股：每 every 根在股票池里按 window 日波动排序，持有最低的 frac（等权）。
    历史至少要 min_obs 个日收益才参与排名（不足 window 时用已有的部分）；能排名的不到 3 只时先等权持有全部。"""

    STATE_ATTRS = PortfolioAgent.STATE_ATTRS + ("bars_seen",)

    def __init__(self, config: AgentConfig) -> None:
        super().__init__(config)
        self.every = int(self.p.get("every", 21))
        self.window = int(self.p.get("window", 252))
        self.min_obs = int(self.p.get("min_obs", 60))
        self.frac = float(self.p.get("frac", 1 / 3))
        self.bars_seen = 0

    def _keep(self) -> int:
        return int(self.p.get("window", 252)) + 5

    def decide(self, ts: int) -> dict[str, float] | None:
        self.bars_seen += 1
        if not _due(self.bars_seen, self.every):
            return None
        live = self.live_symbols()
        if not live:
            return None
        vols = {s: v for s in live if (v := self.vol(s, self.window, self.min_obs))}
        if len(vols) < 3:
            return {s: 1.0 / len(live) for s in live}
        k = max(1, round(len(self.cfg.symbols) * self.frac))
        picks = [s for s, _ in sorted(vols.items(), key=lambda x: x[1])[:k]]
        return {s: 1.0 / len(picks) for s in picks}


class Rsi2Pullback(PortfolioAgent):
    """Connors 式日线回调买入（只做多）：收盘价 > sma_long 日均线且 RSI(rsi_n) < entry 时买入，
    收盘价 > sma_exit 日均线时卖出。最多 max_pos 个仓位，每个 1/max_pos；同一天信号多于空位时先买 RSI 最低的。
    RSI 用 Wilder 平滑。"""

    STATE_ATTRS = PortfolioAgent.STATE_ATTRS + ("holding",)

    def __init__(self, config: AgentConfig) -> None:
        super().__init__(config)
        self.sma_long = int(self.p.get("sma_long", 200))
        self.sma_exit = int(self.p.get("sma_exit", 5))
        self.n = int(self.p.get("rsi_n", 2))
        self.entry = float(self.p.get("entry", 10))
        self.max_pos = int(self.p.get("max_pos", 5))
        self.closes = {s: deque(maxlen=max(self.sma_long, self.sma_exit)) for s in config.symbols}
        self._rsi: dict[str, list] = {}  # sym -> [已见变动数, 平均涨幅, 平均跌幅]
        self.holding: set[str] = set()

    def update(self, sym: str, c: Candle) -> None:
        q = self.closes[sym]
        if q:
            d = c.close - q[-1]
            gain, loss = max(d, 0.0), max(-d, 0.0)
            st = self._rsi.setdefault(sym, [0, 0.0, 0.0])
            st[0] += 1
            if st[0] <= self.n:  # 前 n 个变动：简单平均
                st[1] += gain / self.n
                st[2] += loss / self.n
            else:
                st[1] = (st[1] * (self.n - 1) + gain) / self.n
                st[2] = (st[2] * (self.n - 1) + loss) / self.n
        q.append(c.close)

    def rsi(self, sym: str) -> float | None:
        st = self._rsi.get(sym)
        if not st or st[0] < self.n:
            return None
        if st[2] == 0:
            return 100.0
        return 100.0 - 100.0 / (1.0 + st[1] / st[2])

    @staticmethod
    def _sma(q: deque, n: int) -> float | None:
        if len(q) < n:
            return None
        xs = list(q)[-n:]
        return sum(xs) / n

    def decide(self, ts: int) -> dict[str, float] | None:
        changed = False
        for s in sorted(self.holding):
            m = self._sma(self.closes[s], self.sma_exit)
            if m is not None and self.closes[s][-1] > m:
                self.holding.discard(s)
                changed = True
        cands = []
        for s, q in self.closes.items():
            if s in self.holding:
                continue
            long_ma, r = self._sma(q, self.sma_long), self.rsi(s)
            if long_ma is not None and r is not None and q[-1] > long_ma and r < self.entry:
                cands.append((r, s))
        for _, s in sorted(cands):
            if len(self.holding) >= self.max_pos:
                break
            self.holding.add(s)
            changed = True
        if not changed:
            return None
        return {s: 1.0 / self.max_pos for s in self.holding}


class SwingBand(PortfolioAgent):
    """用户的想法（2026-12-11）：已经持有的股票，涨到"高位"卖掉，跌回"低位"用卖得的钱买回，靠价差攒更多股数。

    高位 / 低位不是固定价，每天按最近 window 天收盘价自己调整（布林带）：
      中线 = window 日均价；高位 = 中线 + k × 标准差；低位 = 中线 − k × 标准差。
    - 每只股票分成"底仓"（core 比例，一直拿着）和"波段仓"（其余部分）。
    - 收盘高于高位 → 卖出这只股票的波段仓，记下卖得的钱；收盘低于低位 → 用这笔钱买回。
    - max_out > 0：卖出后 max_out 天还没跌回低位，就照价买回（防止单边上涨时一直踏空）；
      追回后要等收盘先回到高位以下，才允许再卖（否则单边上涨时会买了又卖、来回空转）。
    - 只动触发的那只股票，其他股票不调；一开始等权全仓持有（和"一直拿着"的起点相同）。
    只做多、不加杠杆。window=20、k=2 是布林带的通用默认值，没有用本地回测挑。
    """

    STATE_ATTRS = PortfolioAgent.STATE_ATTRS + ("bars_seen", "out_since", "bucket", "cooldown")

    def __init__(self, config: AgentConfig) -> None:
        super().__init__(config)
        self.window = int(self.p.get("window", 20))
        self.k = float(self.p.get("k", 2.0))
        self.core = float(self.p.get("core", 0.0))
        self.max_out = int(self.p.get("max_out", 0))
        self.closes = {s: deque(maxlen=self.window) for s in config.symbols}
        self.bars_seen = 0
        self.out_since: dict[str, int] = {}  # 波段仓已卖出的股票 → 卖出时的 bars_seen
        self.bucket: dict[str, float] = {}  # 卖出波段仓得到的钱（买回时只用这笔钱）
        self.cooldown: set[str] = set()  # 超时追回后、还没回到高位以下的股票：暂不卖

    def update(self, sym: str, c: Candle) -> None:
        self.closes[sym].append(c.close)

    def band(self, sym: str) -> tuple[float, float] | None:
        q = self.closes[sym]
        if len(q) < self.window:
            return None
        m = sum(q) / len(q)
        sd = _std(list(q))
        return m - self.k * sd, m + self.k * sd

    def decide(self, ts: int) -> dict[str, float] | None:
        self.bars_seen += 1
        live = [s for s in self.cfg.symbols if s in self.last_close]
        if not live:
            return None
        if self.bars_seen == 1:
            return {s: 1.0 / len(live) for s in live}
        value = {s: self.qty(s) * self.last_close[s] for s in live}
        eq = self.cash() + sum(value.values())
        if eq <= 0:
            return None
        target = dict(value)
        changed = False
        for s in live:
            b = self.band(s)
            if b is None:
                continue
            lo, hi = b
            px = self.closes[s][-1]
            if px <= hi:
                self.cooldown.discard(s)
            if s in self.out_since:
                timeout = self.max_out and self.bars_seen - self.out_since[s] >= self.max_out
                if px < lo or timeout:
                    target[s] = value[s] + self.bucket.pop(s, 0.0)
                    del self.out_since[s]
                    if px > hi:
                        self.cooldown.add(s)
                    changed = True
            elif px > hi and value[s] > 0 and s not in self.cooldown:
                sell = value[s] * (1 - self.core)
                target[s] = value[s] - sell
                self.bucket[s] = sell
                self.out_since[s] = self.bars_seen
                changed = True
        if not changed:
            return None
        return {s: v / eq for s, v in target.items() if v > 0}


STRATEGIES: dict[str, type] = {
    "SwingBand": SwingBand,
    "VolManaged": VolManaged,
    "InverseVol": InverseVol,
    "LowVolSelect": LowVolSelect,
    "Rsi2Pullback": Rsi2Pullback,
}
