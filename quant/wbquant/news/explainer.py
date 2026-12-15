"""新闻解释员：用 Gemini + Google 搜索解释"已经发生的"价格变动，不预测、不给买卖建议。

思路（用户 2026-12-11 提出）：新闻不用来抢先交易，而是用来印证价格为什么这样走；默认我们是最后知道消息的人。
它和策略是分开的：只写记录（quant/news/<美东日期>/），策略暂不读取，以后要用再接。

触发：
- 大盘同涨同跌：关注的个股里 ≥80% 同方向，且 SPY 同方向超过 1%。
- 个股异动：相对所属基准（半导体对 SMH、其他个股对 QQQ、ETF 对 SPY）偏离 ≥3%。
- 收盘日记：每天收盘后写一次，解释大盘和异动个股。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from wbquant import universe
from wbquant.news.gemini import NEWS_DIR, GeminiClient, extract_json

ET = ZoneInfo("America/New_York")
BROAD_SHARE = 0.8
BROAD_SPY = 0.01
SINGLE_REL = 0.03
DIARY_REL = 0.02

GROUP_OF = {
    **{s: ("AI/半导体", "SMH") for s in universe.AI_SEMIS},
    **{s: ("AI/平台", "QQQ") for s in universe.AI_PLATFORMS},
    **{s: ("其他个股", "QQQ") for s in universe.OTHER_STOCKS},
    **{s: ("行业ETF", "SPY") for s in universe.SECTOR_ETFS},
    **{s: ("指数ETF", "SPY") for s in universe.INDEX_ETFS},
}

SYSTEM = """你是美股市场新闻解释员，服务一个只用虚拟资金的模拟盘研究项目。
原则：
1. 默认我们是最后知道消息的人：只解释已经发生的价格变动，不预测走势，不给买卖建议。
2. 用 Google 搜索查找该交易日当天及前一晚发布的新闻、公司公告、经济数据；只使用发布时间早于"截至时间"的信息。
3. 每条解释都要给出处（标题、链接、发布时间）。找不到可靠出处就把原因类型写成"不明"，不要猜，不要编造。
4. 原因类型四选一：宏观（美联储、通胀或就业数据、国债收益率、地缘政治、关税等，影响整个市场）、
   行业（如芯片出口管制、AI 资本开支消息，影响一批同类股票）、公司（财报、业绩指引、评级调整、公司公告，主要影响个股）、不明。
5. 用简体中文；只输出一个 JSON 对象，不要任何其他文字。"""

SCHEMA = """{
  "session_date": "YYYY-MM-DD",
  "market": {"move": "一句话描述大盘涨跌", "driver_type": "宏观|行业|公司|不明", "explanation": "2-4 句原因",
             "confidence": 0.0, "sources": [{"title": "", "url": "", "published": ""}]},
  "stocks": [{"symbol": "", "move": "", "driver_type": "宏观|行业|公司|不明", "explanation": "", "confidence": 0.0,
              "sources": [{"title": "", "url": "", "published": ""}]}],
  "unexplained": ["找不到原因的股票代码"],
  "summary": "给投资新手看的 3-5 句总结"
}"""


@dataclass
class Row:
    symbol: str
    group: str
    bench: str
    price: float
    pre_close: float
    open: float
    chg: float  # 相对昨收
    rel: float = 0.0  # 相对所属基准

    @property
    def since_open(self) -> float:
        return self.price / self.open - 1 if self.open else 0.0


def fetch_table(md) -> tuple[list[Row], str, str]:
    """用 Webull 快照算出所有关注股票今天的涨跌。返回 (行, 交易日, 截至时间 ET)。"""
    snaps = []
    for category, syms in universe.by_category(universe.UNIVERSE).items():
        for i in range(0, len(syms), 20):
            snaps.extend(md.get_snapshot(syms[i : i + 20], category))
    rows, last_ts = [], 0
    for s in snaps:
        sym = s["symbol"]
        price = float(s.get("close") or s.get("price") or 0)
        pre = float(s.get("pre_close") or 0)
        if not price or not pre:
            continue
        group, bench = GROUP_OF.get(sym, ("其他", "SPY"))
        rows.append(Row(sym, group, bench, price, pre, float(s.get("open") or 0), price / pre - 1))
        last_ts = max(last_ts, int(s.get("last_trade_time") or 0))
    chg = {r.symbol: r.chg for r in rows}
    for r in rows:
        r.rel = r.chg - chg.get(r.bench, 0.0) if r.symbol != r.bench else 0.0
    as_of = datetime.fromtimestamp(last_ts / 1000, ET) if last_ts else datetime.now(ET)
    return rows, as_of.date().isoformat(), as_of.strftime("%Y-%m-%d %H:%M")


def detect_events(rows: list[Row]) -> list[dict]:
    """大盘同涨同跌、个股异动。返回事件列表（每个有唯一 key，用来当天去重）。"""
    stocks = [r for r in rows if r.symbol in universe.STOCKS]
    spy = next((r.chg for r in rows if r.symbol == "SPY"), 0.0)
    events = []
    if stocks:
        down = sum(r.chg < 0 for r in stocks) / len(stocks)
        up = sum(r.chg > 0 for r in stocks) / len(stocks)
        if down >= BROAD_SHARE and spy <= -BROAD_SPY:
            events.append({"key": "broad_down", "text": f"大盘同跌：{down:.0%} 的关注个股下跌，SPY {spy:+.2%}"})
        if up >= BROAD_SHARE and spy >= BROAD_SPY:
            events.append({"key": "broad_up", "text": f"大盘同涨：{up:.0%} 的关注个股上涨，SPY {spy:+.2%}"})
    for r in rows:
        if r.symbol != r.bench and abs(r.rel) >= SINGLE_REL:
            side = "up" if r.rel > 0 else "down"
            events.append({"key": f"single_{r.symbol}_{side}", "symbol": r.symbol,
                           "text": f"{r.symbol} 异动：{r.chg:+.2%}，相对 {r.bench} {r.rel:+.2%}"})
    return events


def table_text(rows: list[Row]) -> str:
    lines = ["代码 | 分组 | 现价 | 昨收 | 涨跌 | 开盘以来 | 相对基准"]
    for r in sorted(rows, key=lambda r: (r.group, r.chg)):
        rel = f"{r.rel:+.2%} vs {r.bench}" if r.symbol != r.bench else "-"
        lines.append(f"{r.symbol} | {r.group} | {r.price:.2f} | {r.pre_close:.2f} | {r.chg:+.2%} | {r.since_open:+.2%} | {rel}")
    return "\n".join(lines)


def build_prompt(kind: str, rows: list[Row], session_date: str, as_of: str, events: list[dict]) -> str:
    stocks = [r for r in rows if r.symbol in universe.STOCKS]
    down = sum(r.chg < 0 for r in stocks)
    focus = [e["text"] for e in events]
    if kind == "diary":
        movers = [r for r in rows if r.symbol != r.bench and abs(r.rel) >= DIARY_REL]
        movers = sorted(movers, key=lambda r: -abs(r.rel))[:8]
        focus += [f"{r.symbol} {r.chg:+.2%}（相对 {r.bench} {r.rel:+.2%}）" for r in movers if not any(r.symbol in f for f in focus)]
        task = "这是收盘后的每日复盘：解释今天大盘为什么这样走，以及下面列出的异动股票各自的原因。"
    else:
        task = "盘中出现了下面的异常变动，请解释原因。"
    return f"""交易日：{session_date}（美东）
截至时间：{as_of} ET
{task}
关注个股 {len(stocks)} 只，其中下跌 {down} 只。
需要解释：
{chr(10).join('- ' + f for f in focus) or '- （无明显异动，简要说明大盘即可）'}

全部关注股票的行情（来自 Webull）：
{table_text(rows)}

stocks 只需包含"需要解释"里提到的股票。输出格式（JSON）：
{SCHEMA}"""


def render_markdown(rec: dict) -> str:
    p = rec.get("parsed") or {}
    title = {"diary": "收盘复盘", "event": "盘中异动"}.get(rec["kind"], rec["kind"])
    out = [f"# {title} {rec['session_date']}（截至 {rec['as_of_et']} ET）", ""]
    if not p:
        out += ["（模型回复无法解析，原文如下）", "", rec.get("response_text", "")]
        return "\n".join(out)

    def srcs(items):
        return [f"  - [{s.get('title') or s.get('url')}]({s.get('url')}) {s.get('published', '')}" for s in items or [] if s.get("url")]

    m = p.get("market") or {}
    out += [f"**大盘**：{m.get('move', '')}", "", f"原因（{m.get('driver_type', '不明')}，把握 {m.get('confidence', '-')}）：{m.get('explanation', '')}"]
    out += srcs(m.get("sources"))
    if p.get("stocks"):
        out += ["", "## 个股"]
        for s in p["stocks"]:
            out.append(f"- **{s.get('symbol')}** {s.get('move', '')}：{s.get('driver_type', '不明')}——{s.get('explanation', '')}")
            out += srcs(s.get("sources"))
    if p.get("unexplained"):
        out += ["", f"**没找到原因**：{', '.join(p['unexplained'])}"]
    out += ["", "## 总结", p.get("summary", ""), ""]
    gs = rec.get("grounding_sources") or []
    if gs:
        out += ["## 实际搜索到的网页", "上面各条出处是模型自己写的，可能有出入；下面是 Google 搜索实际返回的网页（经 Google 跳转链接）：", ""]
        out += [f"- [{g.get('title') or '链接'}]({g.get('uri')})" for g in gs]
        out.append("")
    u = rec.get("usage", {})
    out.append(f"_由 {rec['model']} 根据 Google 搜索生成，可能有误，请点来源核对。用量 {u.get('totalTokenCount', '?')} tokens，耗时 {rec['latency_s']:.0f} 秒。_")
    return "\n".join(out)


def explain(kind: str, rows: list[Row], session_date: str, as_of: str, events: list[dict],
            client: GeminiClient | None = None, out_dir: Path = NEWS_DIR) -> dict:
    client = client or GeminiClient()
    prompt = build_prompt(kind, rows, session_date, as_of, events)
    res = client.generate(prompt, system=SYSTEM, search=True, tag=f"{kind}:{session_date}")
    rec = {
        "kind": kind,
        "session_date": session_date,
        "as_of_et": as_of,
        "events": events,
        "model": res.model,
        "latency_s": res.latency_s,
        "usage": res.usage,
        "search_queries": res.queries,
        "grounding_sources": res.sources,
        "prompt": prompt,
        "response_text": res.text,
    }
    try:
        rec["parsed"] = extract_json(res.text)
    except ValueError as e:
        rec["parse_error"] = str(e)
    day_dir = out_dir / session_date
    day_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{datetime.now(ET):%H%M%S}-{kind}"
    (day_dir / f"{stem}.json").write_text(json.dumps(rec, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    (day_dir / f"{stem}.md").write_text(render_markdown(rec) + "\n", encoding="utf-8")
    with (out_dir / "index.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"session_date": session_date, "as_of_et": as_of, "kind": kind,
                            "events": [e["key"] for e in events], "file": f"{session_date}/{stem}.md"}, ensure_ascii=False) + "\n")
    rec["md_path"] = str(day_dir / f"{stem}.md")
    return rec


def calls_today(session_date: str, out_dir: Path = NEWS_DIR) -> tuple[int, set[str]]:
    """当天已经调用了几次、已经解释过哪些事件（用于每日上限与去重）。"""
    idx = out_dir / "index.jsonl"
    n, seen = 0, set()
    if idx.exists():
        for line in idx.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            if r["session_date"] == session_date:
                n += 1
                seen.update(r.get("events", []))
                if r["kind"] == "diary":
                    seen.add("diary")
    return n, seen
