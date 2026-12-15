"""只读行情检查：用个人 Open API key 拉美股 1 分钟线、日线和快照，确认 Nasdaq Basic 权限是否生效。

安全边界：
- 只引入 webull.core 与 webull.data；运行前拦截 webull.trade 的导入（wbquant.safety）。
- 每个请求在签名前按路径白名单检查，只放行行情和 token 路径；不调用任何账户、订单或资金接口。
- 密钥只在内存中使用，不打印、不写入输出文件；token 存在 quant/.secrets/（已加入 .gitignore）。
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# 导入即安装 webull.trade 拦截（wbquant.safety）；GuardedApiClient 在签名前按路径白名单检查每个请求
from wbquant.webull_md import GuardedApiClient  # noqa: E402
from webull.data.common.category import Category  # noqa: E402
from webull.data.common.timespan import Timespan  # noqa: E402
from webull.data.data_client import DataClient  # noqa: E402

QUANT_DIR = Path(__file__).resolve().parents[1]
PROJECT_DIR = QUANT_DIR.parent
KEY_FILE = PROJECT_DIR / "api key.md"
TOKEN_DIR = QUANT_DIR / ".secrets" / "webull_token"
RAW_DIR = QUANT_DIR / "data" / "raw"
PROD_HOST = "api.webull.hk"

GROUPS = {
    Category.US_STOCK.name: ["AAPL", "NVDA", "ANT"],
    Category.US_ETF.name: ["SPY", "QQQ"],
}
ET = ZoneInfo("America/New_York")
HKT = ZoneInfo("Asia/Hong_Kong")


def load_credentials() -> tuple[str, str]:
    """优先读环境变量；否则从 api key.md 中 'key' / 'secret' 下一行读取。不打印任何值。"""
    key, secret = os.getenv("WEBULL_APP_KEY"), os.getenv("WEBULL_APP_SECRET")
    if key and secret:
        return key, secret
    lines = [line.strip() for line in KEY_FILE.read_text(encoding="utf-8").splitlines()]
    found: dict[str, str] = {}
    for i, line in enumerate(lines):
        if line.lower() in ("key", "secret"):
            nxt = next((x for x in lines[i + 1:] if x), "")
            found[line.lower()] = nxt
    if not found.get("key") or not found.get("secret"):
        raise SystemExit("没有在 api key.md 里找到 key / secret 两行")
    return found["key"], found["secret"]


def fmt_time(raw: str) -> str:
    t = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%S.%f%z")
    return f"{t.astimezone(ET):%m-%d %H:%M} ET / {t.astimezone(HKT):%m-%d %H:%M} HKT"


def summarize_bars(label: str, payload: dict) -> None:
    for item in payload.get("result", []):
        bars = item.get("result") or []
        sym, delay = item.get("symbol"), item.get("delay_minutes")
        if not bars:
            print(f"  {label} {sym}: 0 根  delay_minutes={delay}")
            continue
        newest, oldest = bars[0], bars[-1]
        print(
            f"  {label} {sym}: {len(bars)} 根  delay_minutes={delay}  "
            f"最早 {fmt_time(oldest['time'])}  最新 {fmt_time(newest['time'])}  "
            f"最新收盘 {float(newest['close']):.2f}  session={newest.get('trading_session') or '-'}"
        )


def call(name: str, fn, **kwargs) -> dict:
    record: dict = {"request": {"name": name, **{k: v for k, v in kwargs.items()}}}
    try:
        resp = fn(**kwargs)
        record["http_status"] = resp.status_code
        try:
            record["response"] = resp.json()
        except ValueError:
            record["response_text"] = resp.text[:2000]
    except Exception as exc:  # 记录失败原因，不中断其余检查
        record["error"] = f"{type(exc).__name__}: {exc}"
    return record


def main() -> int:
    key, secret = load_credentials()
    TOKEN_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(TOKEN_DIR.parent, 0o700)

    api = GuardedApiClient(key, secret, "hk", connect_timeout=5, timeout=20, token_check_duration_seconds=300)
    api.add_endpoint("hk", PROD_HOST)
    api.set_token_dir(str(TOKEN_DIR))
    api.set_stream_logger(log_level=logging.WARNING)

    print(f"环境：生产行情 {PROD_HOST}（只读）")
    print("如果手机 Webull App 弹出 API 授权确认，请在 5 分钟内确认。\n", flush=True)

    data = DataClient(api)
    md = data.market_data
    records = []
    for category, symbols in GROUPS.items():
        records.append(call("bars_M1", md.get_batch_history_bar, symbols=symbols, category=category,
                            timespan=Timespan.M1.name, count=30))
        records.append(call("bars_D", md.get_batch_history_bar, symbols=symbols, category=category,
                            timespan=Timespan.D.name, count=30))
        records.append(call("snapshot", md.get_snapshot, symbols=symbols, category=category,
                            extend_hour_required=True))

    assert "webull.trade" not in sys.modules, "webull.trade was imported"

    now = datetime.now(timezone.utc)
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    out = RAW_DIR / f"market_check_{now:%Y%m%dT%H%M%SZ}.json"
    out.write_text(json.dumps({
        "fetched_at_utc": now.isoformat(),
        "host": PROD_HOST,
        "purpose": "read-only entitlement check (Nasdaq Basic Non-Display)",
        "records": records,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"现在：{now.astimezone(ET):%m-%d %H:%M} ET / {now.astimezone(HKT):%m-%d %H:%M} HKT\n")
    for rec in records:
        req = rec["request"]
        head = f"[{req['name']}] {req.get('category')} {req.get('symbols')} -> "
        if "error" in rec:
            print(head + rec["error"])
            continue
        print(head + f"HTTP {rec['http_status']}")
        body = rec.get("response")
        if rec["http_status"] != 200:
            print("  " + json.dumps(body if body is not None else rec.get("response_text"), ensure_ascii=False)[:500])
            continue
        if req["name"].startswith("bars"):
            summarize_bars(req["name"], body)
        else:
            items = body if isinstance(body, list) else body.get("result", body)
            print("  " + json.dumps(items, ensure_ascii=False)[:900])
    print(f"\n原始响应已保存：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
