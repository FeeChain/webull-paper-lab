"""从基金公司官网下载公开的基金持仓文件（2026-12-14 用户同意）。

不读任何 key，不碰 quant/ 和 live/。下载的文件当作不可信数据，按基金公司各放一个新文件夹，
用 python -I 解析（见 summarize_fund_holdings.py）。

来源：
- 道富 SSGA：每日持仓 xlsx
- 贝莱德 iShares：先取产品列表 JSON 找到产品页地址，再取 latest-holdings.csv
- 景顺 Invesco：持仓数据接口（JSON）
- SPDR Gold（GLD）：金条清单 PDF
先锋（Vanguard）官网没有找到可直接下载的文件；嘉信（Schwab）拒绝脚本访问（403），不绕过。

用法：python3 -I research/fetch_fund_holdings.py [输出目录]
"""

import json
import sys
import time
import urllib.request
from datetime import date
from pathlib import Path

UA = {"User-Agent": "Mozilla/5.0 (research script; fund holdings for personal study)"}
SSGA = ["SPY", "DIA", "MDY", "BIL", "XLK", "XLC", "XLY", "XLP", "XLE", "XLF", "XLV", "XLI", "XLB", "XLRE", "XLU"]
ISHARES = ["IJR", "IWM", "AGG", "TLT", "IEF", "SHY", "TIP", "LQD", "HYG", "IAU", "USMV", "QUAL", "MTUM", "VLUE", "EFA", "EEM", "AOA", "AOR", "AOM"]
INVESCO = ["QQQ", "RSP", "SPLV"]
ISHARES_SCREENER = ("https://www.ishares.com/us/product-screener/product-screener-v3.1.jsn?dcrPath=/templatedata/config/"
                    "product-screener-v3/data/en/us-ishares/ishares-product-screener-backend-config&siteEntryPassthrough=true")


def get(url: str) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def save(path: Path, url: str, log: list) -> None:
    try:
        data = get(url)
        path.write_bytes(data)
        log.append({"file": path.name, "url": url, "bytes": len(data), "ok": True})
        print(f"  {path.name:28} {len(data):>9,} 字节")
    except Exception as e:  # 一个失败不影响其他
        log.append({"file": path.name, "url": url, "ok": False, "error": str(e)[:200]})
        print(f"  {path.name:28} 失败：{e}")
    time.sleep(1)


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent / "fund_holdings" / "raw" / str(date.today())
    log: list = []
    for d in ("ssga", "ishares", "invesco", "spdr_gold"):
        (out / d).mkdir(parents=True, exist_ok=False)  # 每次新建空文件夹
    print("道富 SSGA")
    for t in SSGA:
        save(out / "ssga" / f"{t}.xlsx", f"https://www.ssga.com/us/en/intermediary/library-content/products/fund-data/etfs/us/holdings-daily-us-en-{t.lower()}.xlsx", log)
    print("贝莱德 iShares")
    save(out / "ishares" / "_screener.json", ISHARES_SCREENER, log)
    pages = {v.get("localExchangeTicker"): v.get("productPageUrl") for v in json.loads((out / "ishares" / "_screener.json").read_text()).values()}
    for t in ISHARES:
        if pages.get(t):
            save(out / "ishares" / f"{t}.csv", f"https://www.ishares.com{pages[t]}/latest-holdings.csv", log)
        else:
            log.append({"file": f"{t}.csv", "ok": False, "error": "产品列表里没有"})
    print("景顺 Invesco")
    for t in INVESCO:
        save(out / "invesco" / f"{t}.json", f"https://dng-api.invesco.com/cache/v1/accounts/en_US/shareclasses/{t}/holdings/fund?idType=ticker&productType=ETF", log)
    print("SPDR Gold")
    save(out / "spdr_gold" / "GLD_bar_list.pdf", "https://www.spdrgoldshares.com/assets/dynamic/GLD/GLD_US_archive_EN.csv", log)
    (out / "_download_log.json").write_text(json.dumps(log, ensure_ascii=False, indent=1))
    ok = sum(x["ok"] for x in log)
    print(f"完成：{ok}/{len(log)} 个文件；合计 {sum(x.get('bytes', 0) for x in log) / 1e6:.1f} MB；目录 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
