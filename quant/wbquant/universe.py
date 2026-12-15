"""股票池：只做美股，按行业分组。用户重点关注 AI 与半导体（2026-12-11）。

注意选股偏差：这些组是"今天"挑的，AI/半导体恰好是过去几年涨得最多的一批，
回测会因此偏乐观。AI/半导体类策略同时和 SMH（半导体 ETF）比较。
"""

AI_SEMIS = ["NVDA", "AMD", "AVGO", "TSM", "ASML", "MU", "QCOM", "ARM", "MRVL", "INTC"]
AI_PLATFORMS = ["MSFT", "GOOGL", "META", "AMZN", "ORCL", "PLTR", "ANT"]
OTHER_STOCKS = ["AAPL", "TSLA", "NFLX", "JPM"]

# 其他行业（2026-12-11 加入，用来检验现有策略离开 AI 股是否还有效）：每组 10 只大盘股，
# 都有完整 5 年日线；避开近几年有分拆的股票（GE、MMM、HON），免得历史价格断层。
# 同样有选股偏差：挑的是今天还在的大公司。
HEALTH = ["LLY", "UNH", "JNJ", "ABBV", "MRK", "PFE", "TMO", "ABT", "ISRG", "AMGN"]
FINANCIALS = ["JPM", "BAC", "WFC", "GS", "MS", "BLK", "SCHW", "AXP", "V", "MA"]
ENERGY = ["XOM", "CVX", "COP", "EOG", "SLB", "OXY", "PSX", "MPC", "VLO", "KMI"]
CONSUMER = ["WMT", "COST", "PG", "KO", "PEP", "MCD", "HD", "LOW", "NKE", "SBUX"]
INDUSTRIALS = ["CAT", "DE", "RTX", "LMT", "GD", "UNP", "UPS", "ETN", "BA", "WM"]
OTHER_SECTORS = HEALTH + FINANCIALS + ENERGY + CONSUMER + INDUSTRIALS

# SPDR 行业 ETF：科技、通信、可选消费、必需消费、能源、金融、医疗、工业、材料、地产、公用事业
SECTOR_ETFS = ["XLK", "XLC", "XLY", "XLP", "XLE", "XLF", "XLV", "XLI", "XLB", "XLRE", "XLU"]
INDEX_ETFS = ["SPY", "QQQ", "SMH"]
ETFS = INDEX_ETFS + SECTOR_ETFS

AI_UNIVERSE = AI_SEMIS + AI_PLATFORMS
STOCKS = list(dict.fromkeys(AI_UNIVERSE + OTHER_STOCKS + OTHER_SECTORS))  # JPM 同时在两组里，去重
UNIVERSE = ETFS + STOCKS

# 日内策略只做流动性最好的几只：AI/半导体为主，加 QQQ/SPY
INTRADAY = ["SPY", "QQQ", "SMH", "NVDA", "AMD", "AVGO", "TSM", "MU"]

BENCHMARK = "SPY"
AI_BENCHMARK = "SMH"


# 只用于研究对比的 ETF（下载日线、和策略结果放在一起比），不进任何 agent 的股票池，也不在 UNIVERSE 里。
# 宽基与海外、因子、一只基金的股债配置、债券、黄金。2026-12-13 加。
RESEARCH_ETFS = [
    "RSP", "VTI", "DIA", "IWM", "MDY", "IJR", "VT", "EFA", "VXUS", "EEM",
    "USMV", "SPLV", "QUAL", "MTUM", "VLUE", "SCHD", "VIG",
    "AOA", "AOR", "AOM",
    "BIL", "SGOV", "SHY", "IEF", "TLT", "AGG", "BND", "TIP", "LQD", "HYG",
    "GLD", "IAU",
]


def category_of(symbol: str) -> str:
    return "US_ETF" if symbol in ETFS or symbol in RESEARCH_ETFS else "US_STOCK"


def by_category(symbols: list[str]) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for s in symbols:
        groups.setdefault(category_of(s), []).append(s)
    return groups
