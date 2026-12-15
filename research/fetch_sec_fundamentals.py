"""从美国证监会（SEC）下载公开的财报数据（2026-12-14 用户同意："好，去算"）。

不读任何 key，不碰 quant/ 和 live/。下载的文件当作不可信数据，放在新建的空文件夹里，
用 python -I 解析（见 price_vs_fundamentals.py）。

来源（SEC EDGAR 公开接口，免费、不需要账号）：
- 股票代码 → 公司编号（CIK）对照表：https://www.sec.gov/files/company_tickers.json
- "frames" 接口：一次返回所有公司某一年的同一个财报数字，例如
  https://data.sec.gov/api/xbrl/frames/us-gaap/Revenues/USD/CY2025.json
- ASML 是外国公司，按国际会计准则申报，单独取它的全部财报数字（companyfacts）。
SEC 要求脚本在 User-Agent 里写"名字 + 联系邮箱"（见 sec.gov 的 Accessing EDGAR Data 页）。
只用通用名字会被拒（403，2026-12-14 试过）。联系方式从环境变量 SEC_USER_AGENT 读，不写进文件；
每秒不超过 10 次。

用法：SEC_USER_AGENT="名字 邮箱" python3 -I research/fetch_sec_fundamentals.py [输出目录]
"""

import json
import os
import sys
import time
import urllib.request
from datetime import date
from pathlib import Path

UA = {"User-Agent": os.environ.get("SEC_USER_AGENT", ""), "Accept-Encoding": "identity"}
YEARS = range(2021, 2026)
# (概念, 单位)。营收在不同公司用不同的名字，几个都取，分析时每家选一个前后一致的。
CONCEPTS = [
    ("Revenues", "USD"),
    ("RevenueFromContractWithCustomerExcludingAssessedTax", "USD"),
    ("RevenueFromContractWithCustomerIncludingAssessedTax", "USD"),
    ("RevenuesNetOfInterestExpense", "USD"),
    ("NetIncomeLoss", "USD"),
    ("EarningsPerShareDiluted", "USD-per-shares"),
    ("EarningsPerShareBasic", "USD-per-shares"),
]
ASML_CIK = "0000937966"


def get(url: str) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def save(path: Path, url: str, log: list) -> None:
    try:
        data = get(url)
        path.write_bytes(data)
        log.append({"file": path.name, "url": url, "bytes": len(data), "ok": True})
        print(f"  {path.name:70} {len(data):>11,} 字节")
    except Exception as e:  # 一个失败不影响其他
        log.append({"file": path.name, "url": url, "ok": False, "error": str(e)[:200]})
        print(f"  {path.name:70} 失败：{e}")
    time.sleep(0.25)


def main() -> int:
    if "@" not in UA["User-Agent"]:
        print("缺少 SEC_USER_AGENT（名字 + 联系邮箱），SEC 不接受匿名脚本请求。")
        return 2
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent / "sec_fundamentals" / "raw" / str(date.today())
    out.mkdir(parents=True, exist_ok=False)  # 每次新建空文件夹
    log: list = []
    save(out / "company_tickers.json", "https://www.sec.gov/files/company_tickers.json", log)
    if not log[-1]["ok"]:
        print("代码对照表下载失败，停止（不换别的方式绕过）。")
        (out / "_log.json").write_text(json.dumps(log, ensure_ascii=False, indent=1))
        return 1
    for concept, unit in CONCEPTS:
        for y in YEARS:
            save(out / f"frame_{concept}_{unit}_CY{y}.json", f"https://data.sec.gov/api/xbrl/frames/us-gaap/{concept}/{unit}/CY{y}.json", log)
    save(out / f"companyfacts_ASML_CIK{ASML_CIK}.json", f"https://data.sec.gov/api/xbrl/companyfacts/CIK{ASML_CIK}.json", log)
    (out / "_log.json").write_text(json.dumps(log, ensure_ascii=False, indent=1))
    bad = [x for x in log if not x["ok"]]
    print(f"完成：{len(log) - len(bad)} 个成功，{len(bad)} 个失败 → {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
