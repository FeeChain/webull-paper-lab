"""新闻解释员（Gemini + Google 搜索）：解释已经发生的价格变动，结果写到 quant/news/<美东日期>/。

用法：
  .venv/bin/python scripts/news_explain.py once                # 立刻对最近一个交易日写一份复盘（收盘后用）
  .venv/bin/python scripts/news_explain.py once --kind event   # 立刻解释当前盘中的异动
  .venv/bin/python scripts/news_explain.py watch               # 盘中每 5 分钟检查一次异动，收盘后写复盘，16:30 ET 退出

费用控制：每个交易日最多调用 --max-calls 次（默认 6，含收盘复盘）；同一事件当天只解释一次。
不预测、不给买卖建议；策略暂不读取这些结果。
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from datetime import time as dtime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wbquant.news.explainer import ET, calls_today, detect_events, explain, fetch_table  # noqa: E402
from wbquant.livelock import live_active  # noqa: E402
from wbquant.news.gemini import GeminiClient  # noqa: E402
from wbquant.webull_md import WebullMarketData  # noqa: E402

CHECK_EVERY_S = 300
OPEN, DIARY_AT, QUIT_AT = dtime(9, 45), dtime(16, 15), dtime(16, 30)


def log(msg: str) -> None:
    print(f"[{datetime.now(ET):%m-%d %H:%M:%S} ET] {msg}", flush=True)


def run_once(md, client, kind: str) -> None:
    rows, session_date, as_of = fetch_table(md)
    events = detect_events(rows)
    log(f"交易日 {session_date}，截至 {as_of} ET，事件：{[e['text'] for e in events] or '无'}")
    rec = explain(kind, rows, session_date, as_of, events, client)
    log(f"已写入 {rec['md_path']}（{rec['latency_s']:.0f} 秒，{rec['usage'].get('totalTokenCount', '?')} tokens）")
    print()
    print(Path(rec["md_path"]).read_text(encoding="utf-8"))


def watch(md, client, max_calls: int) -> None:
    log(f"开始盯盘：每 {CHECK_EVERY_S // 60} 分钟检查一次，当天最多调用 Gemini {max_calls} 次")
    while True:
        now = datetime.now(ET)
        if now.time() >= QUIT_AT or now.weekday() >= 5:
            log("今天结束")
            return
        if now.time() >= OPEN and not live_active():  # 真实下单界面打开时不用这个 key
            try:
                rows, session_date, as_of = fetch_table(md)
                if session_date == now.date().isoformat():  # 休市日快照停在上一个交易日，不处理
                    n, seen = calls_today(session_date)
                    if now.time() >= DIARY_AT:
                        if "diary" not in seen and n < max_calls:
                            rec = explain("diary", rows, session_date, as_of, detect_events(rows), client)
                            log(f"收盘复盘：{rec['md_path']}")
                    else:
                        new = [e for e in detect_events(rows) if e["key"] not in seen]
                        if new and n < max_calls - 1:  # 留一次给收盘复盘
                            rec = explain("event", rows, session_date, as_of, new, client)
                            log(f"异动解释（{', '.join(e['key'] for e in new)}）：{rec['md_path']}")
            except Exception as exc:  # 记录后继续
                log(f"本轮失败：{exc}")
        time.sleep(CHECK_EVERY_S - time.time() % CHECK_EVERY_S + 20)  # 对齐到每 5 分钟过 20 秒


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["once", "watch"])
    ap.add_argument("--kind", choices=["diary", "event"], default="diary")
    ap.add_argument("--max-calls", type=int, default=6)
    ap.add_argument("--model", default=None, help="Gemini 模型名（默认见 wbquant/news/gemini.py）")
    args = ap.parse_args()
    if live_active():
        print("真实下单界面正在运行（共用一个 key），新闻解释员不启动。")
        return 3
    md, client = WebullMarketData(), GeminiClient(model=args.model)
    if args.mode == "once":
        run_once(md, client, args.kind)
    else:
        watch(md, client, args.max_calls)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
