"""解析 fetch_fund_holdings.py 下载的官网持仓文件，汇总每只基金装了什么。

只用 Python 自带库（xlsx 用 zipfile 读），用 python3 -I 运行，下载的文件只当数据读。
输出：每只基金的持仓数量、持仓日期、前 10 大及权重、按行业 / 资产类别的权重。

用法：python3 -I research/summarize_fund_holdings.py research/fund_holdings/raw/2026-12-14
"""

from __future__ import annotations

import csv
import io
import json
import re
import sys
import zipfile
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def xlsx_rows(path: Path) -> list[list[str]]:
    z = zipfile.ZipFile(path)
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", NS):
            shared.append("".join(t.text or "" for t in si.iter(f"{{{NS['m']}}}t")))
    sheet = sorted(n for n in z.namelist() if n.startswith("xl/worksheets/sheet"))[0]
    rows = []
    for r in ET.fromstring(z.read(sheet)).iter(f"{{{NS['m']}}}row"):
        row = {}
        for c in r.findall("m:c", NS):
            col = re.match(r"[A-Z]+", c.get("r")).group()
            v = c.find("m:v", NS)
            if c.get("t") == "s" and v is not None:
                val = shared[int(v.text)]
            elif c.get("t") == "inlineStr":
                val = "".join(t.text or "" for t in c.iter(f"{{{NS['m']}}}t"))
            else:
                val = v.text if v is not None else ""
            row[col] = val
        width = max((ord(k[-1]) - 64 for k in row), default=0)
        rows.append([row.get(chr(65 + i), "") for i in range(width)])
    return rows


def num(x) -> float | None:
    try:
        return float(str(x).replace(",", "").replace("%", "").strip())
    except ValueError:
        return None


def summarize(rows: list[dict], name_key: str, weight_key: str, ticker_key: str | None, group_keys: list[str]) -> dict:
    items = [r for r in rows if num(r.get(weight_key)) is not None]
    total = sum(num(r[weight_key]) for r in items)
    items.sort(key=lambda r: -num(r[weight_key]))
    top = [{"name": r.get(name_key, ""), "ticker": r.get(ticker_key, "") if ticker_key else "", "weight": round(num(r[weight_key]), 3)} for r in items[:10]]
    groups = {}
    for g in group_keys:
        acc = defaultdict(float)
        for r in items:
            acc[(r.get(g) or "（空）").strip()] += num(r[weight_key])
        if len(acc) > 1 or (acc and "（空）" not in acc):
            groups[g] = dict(sorted(((k, round(v, 2)) for k, v in acc.items()), key=lambda kv: -kv[1]))
    return {"n_holdings": len(items), "weight_sum": round(total, 2), "top10": top,
            "top10_weight": round(sum(t["weight"] for t in top), 2), "groups": groups}


def ssga(path: Path) -> dict:
    rows = xlsx_rows(path)
    meta = {r[0].strip(": "): r[1] for r in rows[:6] if len(r) > 1 and r[0]}
    h = next(i for i, r in enumerate(rows) if "Weight" in r and "Name" in r)
    head = rows[h]
    body = []
    for r in rows[h + 1:]:
        if not r or not r[0]:
            break
        body.append(dict(zip(head, r)))
    s = summarize(body, "Name", "Weight", "Ticker", ["Sector"])
    s["as_of"] = meta.get("Holdings", "")
    s["fund_name"] = meta.get("Fund Name", "")
    return s


def ishares(path: Path) -> dict:
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    as_of = next((l.split(",", 1)[1].strip('"') for l in lines[:5] if l.startswith("Fund Holdings as of")), "")
    h = next(i for i, l in enumerate(lines) if "Weight (%)" in l)
    body = []
    for row in csv.DictReader(io.StringIO("\n".join(lines[h:]))):
        if not row.get("Name") or row.get("Weight (%)") in (None, "", "-"):
            if body:
                break
            continue
        body.append(row)
    s = summarize(body, "Name", "Weight (%)", "Ticker", ["Asset Class", "Sector", "Location"])
    s["as_of"] = as_of
    s["fund_name"] = lines[0].strip('"')
    return s


def invesco(path: Path) -> dict:
    d = json.loads(path.read_text())
    body = d.get("holdings", [])
    s = summarize(body, "issuerName", "percentageOfTotalNetAssets", "ticker", ["securityTypeName"])
    s["as_of"] = d.get("effectiveBusinessDate", "")
    return s


def main() -> int:
    root = Path(sys.argv[1])
    out = {}
    for p in sorted((root / "ssga").glob("*.xlsx")):
        out[p.stem] = {"source": "道富 SSGA", **ssga(p)}
    for p in sorted((root / "ishares").glob("*.csv")):
        out[p.stem] = {"source": "贝莱德 iShares", **ishares(p)}
    for p in sorted((root / "invesco").glob("*.json")):
        out[p.stem] = {"source": "景顺 Invesco", **invesco(p)}
    dst = root.parent.parent / f"summary_{root.name}.json"
    dst.write_text(json.dumps(out, ensure_ascii=False, indent=1))
    for t, s in out.items():
        g = s["groups"]
        main_group = next(iter(g.values()), {}) if g else {}
        top3 = "、".join(f"{x['ticker'] or x['name'][:18]} {x['weight']:.1f}%" for x in s["top10"][:3])
        print(f"{t:5} {s['as_of']:>13}  {s['n_holdings']:>5} 只  合计 {s['weight_sum']:>6.1f}%  前10 {s['top10_weight']:>5.1f}%  前3：{top3}")
    print("已写：", dst)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
