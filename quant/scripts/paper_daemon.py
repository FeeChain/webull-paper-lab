"""模拟盘守护：每个美股交易日自动启动、收盘后自动停止，进程意外退出时自动重启。

用法（在 quant/ 目录，开一个终端一直挂着即可；Ctrl-C 停止）：
  .venv/bin/python scripts/paper_daemon.py                 # 账本 main，全部 agent
  .venv/bin/python scripts/paper_daemon.py --book trial2 --agents orb meanrev

时间（美东，夏令时/冬令时自动换算）：
- 每个工作日 09:15 启动（预热约 3 分钟，9:30 开盘前就绪）；16:20 停止（日线 16:10 推送、决策后再停）。
  香港时间：冬令时 22:15 ~ 次日 05:20，夏令时 21:15 ~ 次日 04:20。
- 节假日不需要日历：休市日没有新 K 线，agent 不会决策，到点照常停止。
- 运行期间用 macOS 的 caffeinate 防止电脑空闲睡眠（合上笔记本盖子仍会睡眠）。
- 同时启动新闻解释员（scripts/news_explain.py watch）：盘中异动时用 Gemini 查原因，收盘后写复盘，
  每天最多 6 次调用；--no-news 关闭。结果在 quant/news/<美东日期>/。
- 真实下单界面（webull-lab/live/）打开时，几秒内停掉模拟盘和新闻解释员（它们共用一个 key）；界面关闭后自动恢复。
- 日志：quant/paper/<book>/logs/<美东日期>.log（新闻解释员另写 <美东日期>-news.log）。
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

QUANT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(QUANT_DIR))

from wbquant.livelock import live_active  # noqa: E402

ET = ZoneInfo("America/New_York")
START_AT = dtime(9, 15)
STOP_AT = dtime(16, 20)
MAX_RESTARTS_PER_DAY = 5
POLL_S = 5


def session_window(now: datetime) -> tuple[datetime, datetime]:
    """返回当前或下一个运行窗口 (开始, 结束)，都是美东时区。now 落在窗口内时返回当前窗口。"""
    now = now.astimezone(ET)
    day = now.date()
    for _ in range(8):
        if day.weekday() < 5:
            start = datetime.combine(day, START_AT, tzinfo=ET)
            stop = datetime.combine(day, STOP_AT, tzinfo=ET)
            if now < stop:
                return start, stop
        day += timedelta(days=1)
    raise RuntimeError("no weekday found")  # 不会发生


def sleep_until(when: datetime) -> None:
    """按墙上时间等待。每次最多睡 60 秒再看表：macOS 睡眠期间 time.sleep 的计时会暂停，一次长睡会醒晚。"""
    while (left := (when - datetime.now(ET)).total_seconds()) > 0:
        time.sleep(min(left, 60))


def log(msg: str) -> None:
    print(f"[{datetime.now(ET):%Y-%m-%d %H:%M:%S} ET] {msg}", flush=True)


def start_news(log_dir: Path) -> subprocess.Popen | None:
    if not os.environ.get("GEMINI_API_KEY"):
        log("没有 GEMINI_API_KEY，新闻解释员不启动")
        return None
    f = (log_dir / f"{datetime.now(ET):%Y-%m-%d}-news.log").open("a", encoding="utf-8")
    log("启动新闻解释员")
    return subprocess.Popen(
        [sys.executable, str(QUANT_DIR / "scripts" / "news_explain.py"), "watch"], cwd=QUANT_DIR, stdout=f, stderr=subprocess.STDOUT
    )


def start_node(book: str, agents: list[str] | None, stop: datetime, log_dir: Path) -> subprocess.Popen:
    remaining = (stop - datetime.now(ET)).total_seconds()
    cmd = [sys.executable, str(QUANT_DIR / "scripts" / "run_agents_paper.py"), "--book", book, "--duration", str(int(remaining))]
    if agents:
        cmd += ["--agents", *agents]
    log_path = log_dir / f"{datetime.now(ET):%Y-%m-%d}.log"
    log(f"启动模拟盘（约 {remaining / 3600:.1f} 小时），日志：{log_path}")
    return subprocess.Popen(cmd, cwd=QUANT_DIR, stdout=log_path.open("a", encoding="utf-8"), stderr=subprocess.STDOUT)


def stop_proc(p: subprocess.Popen | None, timeout: float = 60) -> None:
    """先发 SIGTERM 让它正常收尾，超时再强制结束（账本每笔成交都已原子写入，强制结束也不会损坏）。
    不用 Ctrl-C（SIGINT）：守护进程在后台运行时，子进程会继承"忽略 SIGINT"。"""
    if p is None or p.poll() is not None:
        return
    p.terminate()
    try:
        p.wait(timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()


def run_session(book: str, agents: list[str] | None, stop: datetime, news: bool = True) -> None:
    """运行到 stop。期间真实下单界面一打开，就停掉模拟盘和新闻解释员；界面关闭后再启动它们。"""
    log_dir = QUANT_DIR / "paper" / book / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    caff = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())]) if sys.platform == "darwin" else None  # 运行期间不让电脑空闲睡眠
    node = news_proc = None
    restarts = 0
    try:
        while (stop - datetime.now(ET)).total_seconds() > 60:
            if live_active():
                stop_proc(node)
                stop_proc(news_proc)
                node = news_proc = None
                log("真实下单界面已打开：模拟盘和新闻解释员暂停")
                while live_active() and (stop - datetime.now(ET)).total_seconds() > 60:
                    time.sleep(POLL_S)
                if live_active():
                    break
                log("真实下单界面已关闭：恢复模拟盘")
                continue
            if node is None:
                node = start_node(book, agents, stop, log_dir)
            if news and news_proc is None:
                news_proc = start_news(log_dir)
                news = news_proc is not None
            time.sleep(POLL_S)
            if node.poll() is not None and (stop - datetime.now(ET)).total_seconds() > 60 and not live_active():
                restarts += 1
                if restarts > MAX_RESTARTS_PER_DAY:
                    log(f"今天已意外退出 {restarts} 次，不再重启，请查看日志 {log_dir}")
                    return
                log(f"模拟盘意外退出（退出码 {node.returncode}），60 秒后第 {restarts} 次重启")
                node = None
                sleep_until(datetime.now(ET) + timedelta(seconds=60))
        if node is not None:
            node.wait(timeout=180)  # 它按 --duration 自己在收盘后停下
            log(f"今天的模拟盘已结束（退出码 {node.returncode}）")
        if news_proc is not None and news_proc.poll() is None:  # 新闻解释员写完收盘复盘后在 16:30 ET 自己退出
            deadline = time.time() + 900
            while news_proc.poll() is None and time.time() < deadline and not live_active():
                time.sleep(POLL_S)
    finally:
        stop_proc(node)
        stop_proc(news_proc)
        if caff is not None:
            caff.terminate()


def _raise_interrupt(*_):
    raise KeyboardInterrupt


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", default="main")
    ap.add_argument("--agents", nargs="*", default=None)
    ap.add_argument("--no-news", action="store_true", help="不启动 Gemini 新闻解释员")
    args = ap.parse_args()
    signal.signal(signal.SIGTERM, _raise_interrupt)  # 系统服务（launchd）停止时发 SIGTERM：先让模拟盘正常收尾再退出
    log(f"守护启动：账本 {args.book}，每个工作日美东 {START_AT:%H:%M}~{STOP_AT:%H:%M} 运行")
    log(f"新闻解释员：{'已找到' if os.environ.get('GEMINI_API_KEY') else '没有找到'} GEMINI_API_KEY")
    try:
        while True:
            start, stop = session_window(datetime.now(ET))
            wait = (start - datetime.now(ET)).total_seconds()
            if wait > 0:
                hk = start.astimezone(ZoneInfo("Asia/Hong_Kong"))
                log(f"下一次启动：美东 {start:%m-%d %H:%M}（香港 {hk:%m-%d %H:%M}），等待 {wait / 3600:.1f} 小时")
                sleep_until(start)
            run_session(args.book, args.agents, stop, news=not args.no_news)
    except KeyboardInterrupt:
        log("守护已停止")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
