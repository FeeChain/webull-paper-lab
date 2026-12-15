"""模拟盘实时仪表盘：本机网页，只读。

用法（在 quant/ 目录）：
  .venv/bin/python scripts/dashboard.py              # 打开 http://127.0.0.1:8780
  .venv/bin/python scripts/dashboard.py --book trial2 --port 8781

装成系统服务后（scripts/daemon_service.sh install）会随守护进程一起运行，不用手动启动。

数据来源：quant/paper/<账本>/ 下的账本、成交与净值记录（模拟盘写的文件）。估值由模拟盘引擎负责：
交易时段每分钟按最新价写 <agent>/mark.json（净值、持仓价格、昨收），仪表盘直接显示，不自己估值。
没有 mark.json 时（引擎还没写过）退回"最近成交价 → 成本价"。--quotes 才会另外查 Webull 快照（默认不查）。
所有数字都来自虚拟账户，与真实账户无关。页面只读，没有任何下单或修改功能。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

QUANT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(QUANT_DIR))

from wbquant.livelock import live_active  # noqa: E402
from wbquant.strategies.agents import AGENT_NAMES_CN, AGENT_SPECS  # noqa: E402
from wbquant.universe import by_category  # noqa: E402

ET = ZoneInfo("America/New_York")
HK = ZoneInfo("Asia/Hong_Kong")
PAPER_DIR = QUANT_DIR / "paper"
NEWS_DIR = QUANT_DIR / "news"
PAGE = Path(__file__).with_name("dashboard.html")
START_CASH = 100_000.0
QUOTE_EVERY_S = 60


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def read_jsonl(path: Path) -> list[dict]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    rows = []
    for line in text.splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            pass  # 正在写的最后一行可能不完整
    return rows


def group_of(name: str) -> str:
    _, spec = AGENT_SPECS[name]
    if spec["bar_spec"] != "1-DAY":
        return "日内"
    if name.startswith("bench") or name == "benchmark":
        return "基准"
    if name.endswith("_ai") or name == "sector_rot":
        return "AI 与行业 ETF"
    return "其他行业"


class Quotes:
    """后台线程每分钟查一次持仓股票的最新价。"""

    def __init__(self) -> None:
        self.prices: dict[str, dict] = {}
        self.wanted: dict[str, set[str]] = {}  # 每个账本要查的股票，合起来查
        self.as_of = ""
        self.note = "还没有查询"
        self._md = None
        self._lock = threading.Lock()

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name="quotes").start()

    def want(self, symbols: set[str], book: str = "main") -> None:
        with self._lock:
            self.wanted[book] = set(symbols)

    def _loop(self) -> None:
        while True:
            try:
                self.refresh()
            except Exception as exc:  # noqa: BLE001 - 行情失败不影响页面，下次再试
                self.note = f"行情查询失败：{str(exc)[:120]}"
            time.sleep(QUOTE_EVERY_S)

    def refresh(self) -> None:
        with self._lock:
            syms = sorted(set().union(*self.wanted.values()))
        if not syms:
            self.note = "没有持仓，不用查行情"
            return
        if live_active():
            self.note = "真实下单界面打开中，暂停查行情（共用一个 key）"
            return
        if self._md is None:
            from wbquant.webull_md import WebullMarketData  # noqa: PLC0415

            self._md = WebullMarketData()
        got: dict[str, dict] = {}
        for category, group in by_category(syms).items():
            for i in range(0, len(group), 20):
                for s in self._md.get_snapshot(group[i : i + 20], category):
                    price = float(s.get("price") or s.get("close") or 0)
                    if price:
                        got[s["symbol"]] = {"price": price, "pre_close": float(s.get("pre_close") or 0)}
        self.prices.update(got)
        self.as_of = datetime.now(ET).strftime("%H:%M:%S")
        self.note = f"{len(got)}/{len(syms)} 只持仓已更新"


def paper_info(name: str, running: dict) -> dict:
    """模拟盘 meta.json 里记的 agent 信息优先（引擎实际在跑什么），没有再按 agents.toml。"""
    if name in AGENT_SPECS:
        info = live_info(name)
    else:
        info = {"agent": name, "label": name, "group": "候选做法", "strategy": "", "bar_spec": running.get("bar_spec", "1-DAY")}
    for k in ("label", "group", "strategy", "bar_spec"):
        if running.get(k):
            info[k] = running[k]
    return info


def live_info(name: str) -> dict:
    cls, spec = AGENT_SPECS[name]
    return {"agent": name, "label": AGENT_NAMES_CN.get(name, name), "group": group_of(name),
            "strategy": cls.__name__, "bar_spec": spec["bar_spec"]}


def mark_prices(book_dir: Path) -> dict[str, dict]:
    """所有 agent 的 mark.json 合起来：每只股票引擎最新的价格（取时间最新的一份）和昨收，以及估值时间。"""
    out: dict[str, dict] = {}
    for f in book_dir.glob("*/mark.json"):
        m = read_json(f)
        ts, t = int(m.get("ts") or 0), m.get("time_et", "")
        for sym, (price, prev) in (m.get("prices") or {}).items():
            cur = out.setdefault(sym, {"ts": -1, "price": None, "prev_close": None, "time_et": ""})
            if price and ts >= cur["ts"]:
                cur.update(ts=ts, price=float(price), time_et=t)
            if prev:
                cur["prev_close"] = float(prev)
    return out


def mark_matches_ledger(mark: dict, led: dict) -> bool:
    """引擎的估值是在账本最近一次变动之后写的（现金和持仓数量都对得上），就直接用引擎算的净值。"""
    if not mark or not led or abs(float(mark.get("cash", 0)) - float(led.get("cash", 0))) > 0.01:
        return False
    held = {s: int(h.get("qty", 0)) for s, h in led.get("positions", {}).items() if int(h.get("qty", 0))}
    return held == {s: int(p.get("qty", 0)) for s, p in (mark.get("positions") or {}).items()}


def last_fill_prices(book_dir: Path) -> dict[str, float]:
    """账本里每只股票最近一笔模拟成交的价格（不查行情时用来估值）。"""
    latest: dict[str, tuple[int, float]] = {}
    for f in book_dir.glob("*/fill.jsonl"):
        for r in read_jsonl(f):
            s, ts = r.get("symbol"), int(r.get("ts") or 0)
            if s and r.get("price") and ts >= latest.get(s, (-1, 0))[0]:
                latest[s] = (ts, float(r["price"]))
    return {s: px for s, (_, px) in latest.items()}


def agent_state(book_dir: Path, name: str, quotes: Quotes, today: str, info: dict | None = None,
                replay_px: dict | None = None, fill_px: dict | None = None, book_px: dict | None = None) -> dict:
    """replay_px 不为空时是历史回放：持仓按回放最后一天的收盘价估值，不查实时行情，曲线不加"现在"这一点。
    模拟盘：引擎的 mark.json 和账本对得上就直接用引擎的净值和价格；对不上（刚成交、引擎还没写）就用
    book_px（引擎写的最新价）乘账本数量；再没有才用最近成交价、成本价。"""
    info = info or live_info(name)
    led = read_json(book_dir / "ledgers" / f"{name}.json")
    rec = book_dir / name
    mark = read_json(rec / "mark.json") if replay_px is None else {}
    own = (mark.get("positions") or {}) if mark_matches_ledger(mark, led) else None
    equity_rows = read_jsonl(rec / "equity.jsonl")
    fills = read_jsonl(rec / "fill.jsonl")
    rejects = read_jsonl(rec / "reject.jsonl")
    decisions = read_jsonl(rec / "decision.jsonl")
    cash = float(led.get("cash", START_CASH))
    start = float(led.get("start_cash", START_CASH))
    positions = []
    mv = 0.0
    day_pnl_known = True
    day_pnl = 0.0
    for sym, h in sorted(led.get("positions", {}).items()):
        qty = int(h.get("qty", 0))
        if not qty:
            continue
        engine_px = (own or {}).get(sym, {}).get("price") or ((book_px or {}).get(sym) or {}).get("price")
        q = quotes.prices.get(sym, {}) if replay_px is None else {"price": replay_px.get(sym)}
        if engine_px and replay_px is None:
            q = {"price": float(engine_px)}  # 引擎估值；今日盈亏按净值算（见下）
            src = "引擎估值"
        else:
            src = "行情" if q.get("price") else "成交价" if (fill_px or {}).get(sym) else "成本价"
        price = q.get("price") or (fill_px or {}).get(sym) or float(h.get("avg_px", 0))
        value = qty * price
        mv += value
        if replay_px is not None:
            pass
        elif q.get("pre_close"):
            day_pnl += qty * (price - q["pre_close"])
        else:
            day_pnl_known = False
        positions.append({"symbol": sym, "qty": qty, "avg_px": h.get("avg_px"), "price": price, "quoted": src in ("行情", "引擎估值"), "px_source": src,
                          "value": value, "pnl": qty * (price - float(h.get("avg_px", 0)))})
    equity = float(mark["equity"]) if own is not None and mark.get("equity") is not None else cash + mv
    for p in positions:
        p["weight"] = p["value"] / equity if equity else 0
    # 净值曲线：每天最后一条 + 今天的全部（日线 agent 每天收盘只记一条）
    by_day: dict[str, tuple[str, float]] = {}
    today_pts = []
    for r in equity_rows:
        t = r.get("time_et", "")
        by_day[t[:10]] = (t[:16], r["equity"])
        if t[:10] == today:
            today_pts.append((t[:16], r["equity"]))
    curve = [v for d, v in sorted(by_day.items()) if d != today] + today_pts
    if replay_px is None:
        if not day_pnl_known:  # 没有实时行情：今日盈亏 = 现在的估值 − 昨天最后一条净值（估算）
            prev = [v for d, v in sorted(by_day.items()) if d < today]
            day_pnl, day_pnl_known = (equity - prev[-1][1], True) if prev else (0.0, False)
        curve.append((datetime.now(ET).strftime("%Y-%m-%dT%H:%M"), round(equity, 2)))
    elif len(curve) >= 2:
        day_pnl = curve[-1][1] - curve[-2][1]
    fills_today = [f for f in fills if f.get("time_et", "")[:10] == today]
    return {
        **info,
        "group": info.get("group") or (group_of(name) if name in AGENT_SPECS else "候选做法"),
        "started": bool(led),
        "equity": round(equity, 2),
        "cash": round(cash, 2),
        "cash_pct": cash / equity if equity else 1,
        "total_return": equity / start - 1,
        "day_pnl": round(day_pnl, 2) if day_pnl_known else None,
        "fees": round(float(led.get("fees", 0.0)), 4),
        "n_fills": int(led.get("n_fills", 0)),
        "fills_today": fills_today[-50:],
        "rejects_today": sum(1 for r in rejects if r.get("time_et", "")[:10] == today),
        "last_decision": decisions[-1] if decisions else None,
        "positions": positions,
        "curve": curve[-1500:],
    }


def tail(path: Path, n: int) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    except OSError:
        return []


def system_state(book_dir: Path) -> dict:
    now = datetime.now(ET)
    day = now.strftime("%Y-%m-%d")
    session_log = book_dir / "logs" / f"{day}.log"
    lines = tail(session_log, 4000)
    errors = [ln for ln in lines if "ERROR" in ln or "Traceback" in ln]
    procs = subprocess.run(["pgrep", "-fl", "run_agents_paper.py|news_explain.py|paper_daemon.py"],
                           capture_output=True, text=True).stdout
    news = sorted((NEWS_DIR / day).glob("*.md")) if (NEWS_DIR / day).exists() else []
    return {
        "now_et": now.strftime("%m-%d %H:%M:%S"),
        "now_hk": now.astimezone(HK).strftime("%m-%d %H:%M"),
        "today": day,
        "daemon": "paper_daemon.py" in procs,
        "node": "run_agents_paper.py" in procs,
        "news_proc": "news_explain.py" in procs,
        "live_ui": live_active(),
        "daemon_log": tail(book_dir / "logs" / "daemon.log", 6),
        "errors_today": len(errors),
        "last_errors": [e[-220:] for e in errors[-3:]],
        "news": [{"name": p.name, "text": p.read_text(encoding="utf-8", errors="replace")[:4000]} for p in news[-3:]],
    }


class App:
    def __init__(self, book: str, quotes: Quotes | None = None) -> None:
        self.book_dir = PAPER_DIR / book
        self.book = book
        self.quotes = quotes or Quotes()

    def state(self) -> dict:
        meta = read_json(self.book_dir / "meta.json")
        if meta.get("replay"):
            today = meta["as_of"]
            px = meta.get("last_px", {})
            agents = [agent_state(self.book_dir, i["agent"], self.quotes, today, i, px) for i in meta["agents"]]
            return {"book": self.book, "replay": {k: meta.get(k) for k in ("start", "as_of", "cost_bps", "note")},
                    "books": list_books(), "system": system_state(self.book_dir),
                    "quotes": {"as_of": "", "note": "回放不查行情", "spy_day": None}, "agents": agents}
        today = datetime.now(ET).strftime("%Y-%m-%d")
        fill_px = last_fill_prices(self.book_dir)
        book_px = mark_prices(self.book_dir)
        running = meta.get("agents") or {}
        names = [n for n in running if n in AGENT_SPECS or running[n].get("label")] or list(AGENT_SPECS)
        agents = [agent_state(self.book_dir, n, self.quotes, today, paper_info(n, running.get(n) or {}), fill_px=fill_px, book_px=book_px)
                  for n in names]
        self.quotes.want({p["symbol"] for a in agents for p in a["positions"]} | {"SPY"}, self.book)
        spy = self.quotes.prices.get("SPY", {})
        spy_day = (spy["price"] / spy["pre_close"] - 1) if spy.get("pre_close") else None
        quotes = {"as_of": self.quotes.as_of, "note": self.quotes.note, "spy_day": spy_day, "valued_by": "quotes" if self.quotes.as_of else "fill"}
        if book_px and not self.quotes.as_of:
            latest = max(v["time_et"] for v in book_px.values())
            spx = book_px.get("SPY") or {}
            quotes = {"as_of": latest[5:16].replace("T", " "), "valued_by": "engine",
                      "note": "持仓按模拟盘引擎的最新价估值（交易时段每分钟更新）",
                      "spy_day": spx["price"] / spx["prev_close"] - 1 if spx.get("price") and spx.get("prev_close") else None}
        return {
            "book": self.book,
            "replay": None,
            "books": list_books(),
            "system": system_state(self.book_dir),
            "quotes": quotes,
            "agents": agents,
        }


BOOK_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


def list_books() -> list[dict]:
    out = []
    for d in sorted(PAPER_DIR.iterdir()) if PAPER_DIR.exists() else []:
        if d.is_dir() and BOOK_RE.match(d.name) and ((d / "ledgers").exists() or (d / "meta.json").exists() or d.name == "main"):
            out.append({"book": d.name, "replay": bool(read_json(d / "meta.json").get("replay"))})
    return out


def make_server(app: App, port: int) -> ThreadingHTTPServer:
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:  # 不刷屏
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.headers.get("Host") not in allowed_hosts:  # 防 DNS 重绑定：只接受本机地址
                return self._send(403, b"forbidden", "text/plain")
            if self.path.split("?")[0] == "/":
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if self.path.split("?")[0] == "/api/state":
                q = parse_qs(urlparse(self.path).query)
                book = q.get("book", [app.book])[0]
                if not BOOK_RE.match(book) or not (PAPER_DIR / book).is_dir():
                    return self._send(404, b"no such book", "text/plain")
                target = app if book == app.book else App(book, app.quotes)
                body = json.dumps(target.state(), ensure_ascii=False, default=str).encode("utf-8")
                return self._send(200, body, "application/json; charset=utf-8")
            return self._send(404, b"not found", "text/plain")

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", default="main")
    ap.add_argument("--port", type=int, default=8780)
    ap.add_argument("--quotes", action="store_true",
                    help="另外向 Webull 查实时行情（会和模拟盘共用 key 与 token；默认不查，只读文件，完全不打扰模拟盘）")
    args = ap.parse_args()
    app = App(args.book)
    if args.quotes:
        app.state()  # 先登记要查的股票
        app.quotes.start()
    else:
        app.quotes.note = "不查行情：持仓按模拟盘引擎写的估值显示；没有时用最近成交价（仪表盘只读文件，不连 Webull）"
    srv = make_server(app, args.port)
    print(f"模拟盘仪表盘：http://127.0.0.1:{args.port}（账本 {args.book}，只读）", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
