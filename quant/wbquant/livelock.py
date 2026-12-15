"""读取真实下单界面（webull-lab/live/）留下的标记文件。

真实下单界面打开时会创建 webull-lab/run/live.lock，写入自己的进程号；关闭时删除。
模拟盘和新闻解释员与它共用同一个 Webull key，所以标记存在（且进程还活着）时，它们不运行。
这里只读文件，不导入 live/ 的任何代码。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

LIVE_LOCK = Path(__file__).resolve().parents[2] / "run" / "live.lock"


def live_active(path: Path = LIVE_LOCK) -> bool:
    try:
        pid = int(json.loads(path.read_text(encoding="utf-8")).get("pid") or 0)
    except (OSError, ValueError, json.JSONDecodeError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False  # 界面异常退出留下的旧文件
    except PermissionError:
        return True
    return True
