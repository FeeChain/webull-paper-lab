"""守护脚本的时间窗口计算（不联网）。"""

import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from paper_daemon import ET, session_window  # noqa: E402

HK = ZoneInfo("Asia/Hong_Kong")


def w(*args):
    start, stop = session_window(datetime(*args, tzinfo=ET))
    return start.strftime("%a %m-%d %H:%M"), stop.strftime("%H:%M")


def test_window_today_before_and_during_session():
    assert w(2026, 12, 9, 8, 0) == ("Wed 12-09 09:15", "16:20")
    assert w(2026, 12, 9, 11, 0) == ("Wed 12-09 09:15", "16:20")  # 盘中启动：当前窗口，马上开始


def test_window_after_close_and_weekend_skips_to_next_weekday():
    assert w(2026, 12, 9, 16, 30) == ("Thu 12-10 09:15", "16:20")
    assert w(2026, 12, 11, 17, 0) == ("Mon 12-14 09:15", "16:20")  # 周五收盘后 → 下周一
    assert w(2026, 12, 12, 12, 0) == ("Mon 12-14 09:15", "16:20")  # 周六


def test_hong_kong_time_follows_us_daylight_saving():
    winter, _ = session_window(datetime(2026, 12, 9, 8, 0, tzinfo=ET))
    summer, _ = session_window(datetime(2027, 3, 16, 8, 0, tzinfo=ET))  # 美国 2027-03-14 进入夏令时
    assert winter.astimezone(HK).strftime("%H:%M") == "22:15"
    assert summer.astimezone(HK).strftime("%H:%M") == "21:15"


def test_session_pauses_for_live_ui_and_resumes(monkeypatch, tmp_path):
    """真实下单界面打开 → 停掉模拟盘和新闻解释员；关闭 → 重新启动。用 sleep 进程代替真实进程。"""
    import subprocess
    from datetime import timedelta

    import paper_daemon as d

    class Done(Exception):
        pass

    started, news_started = [], []
    live_calls = {"n": 0}

    def fake_live():
        live_calls["n"] += 1
        return 3 <= live_calls["n"] <= 6  # 第 3~6 次检查时界面开着

    def fake_node(book, agents, stop, log_dir):
        if started:
            raise Done  # 第二次启动 = 已恢复
        started.append(subprocess.Popen(["sleep", "60"]))
        return started[-1]

    def fake_news(log_dir):
        news_started.append(subprocess.Popen(["sleep", "60"]))
        return news_started[-1]

    monkeypatch.setattr(d, "QUANT_DIR", tmp_path)
    monkeypatch.setattr(d, "POLL_S", 0.05)
    monkeypatch.setattr(d, "live_active", fake_live)
    monkeypatch.setattr(d, "start_node", fake_node)
    monkeypatch.setattr(d, "start_news", fake_news)
    try:
        d.run_session("t", None, datetime.now(ET) + timedelta(hours=1), news=True)
    except Done:
        pass
    assert len(started) == 1 and started[0].poll() is not None  # 界面打开时模拟盘被停掉
    assert len(news_started) == 1 and news_started[0].poll() is not None  # 新闻解释员也被停掉（恢复时先启动模拟盘）
    for p in news_started:
        if p.poll() is None:
            p.kill()
