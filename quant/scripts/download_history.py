"""把股票池的历史 K 线从 Webull 下载到本地 Nautilus 数据目录（Parquet），供回测使用。

用法：
  .venv/bin/python scripts/download_history.py                       # 全部股票日线 5 年 + 日内股票 1 分钟线 180 天
  .venv/bin/python scripts/download_history.py --minute               # --minute 后面不跟股票 = 只下日线
  .venv/bin/python scripts/download_history.py --daily SMH --minute SMH --skip-existing
  .venv/bin/python scripts/download_history.py --daily --daily-file data/index_members_2026-12-12.tsv --minute   # 只下名单里的日线

单只股票出错（如 Webull 没有这只）只记一行，接着下一只；真实下单界面打开（run/live.lock）就停下。

数据目录：quant/data/catalog（已加入 .gitignore）。每次写入前先删掉同一 K 线类型的旧文件，避免时间段重叠造成重复 K 线。
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nautilus_trader.persistence import ParquetDataCatalog  # noqa: E402

from wbquant.adapter.bars import FIXED_BARS, bar_type, make_equity, to_bar, to_ns  # noqa: E402
from wbquant.adapter.data import fetch_history  # noqa: E402
from wbquant.livelock import live_active  # noqa: E402
from wbquant.universe import INTRADAY, UNIVERSE, by_category  # noqa: E402
from wbquant.webull_md import MAX_BARS_PER_REQUEST, MAX_SYMBOLS_PER_REQUEST, WebullMarketData  # noqa: E402

CATALOG_DIR = Path(__file__).resolve().parents[1] / "data" / "catalog"

JOBS = {
    # Webull 限制：日线最多回溯 1825 天，分钟线最多 180 天（2026-12-11 实测报错信息）
    "daily": dict(step=1, agg="DAY", timespan="D", length=None, days=1820),
    "minute": dict(step=1, agg="MINUTE", timespan="M1", length=timedelta(minutes=1), days=179),
}


def prefetch_daily(md: WebullMarketData, symbols: list[str], start_ns: int) -> dict[str, list]:
    """日线 20 只一批往前翻页取（Webull 一次请求最多 20 只，比逐只快约 20 倍），返回 {symbol: 从旧到新的 RawBar}。
    Webull 没有的代码会让整批报错并点名：剔掉它重试；还是出错的批留给后面逐只下载。"""
    out: dict[str, list] = {}
    start_ms = start_ns // 1_000_000
    for category, syms in by_category(symbols).items():
        for i in range(0, len(syms), MAX_SYMBOLS_PER_REQUEST):
            if live_active():
                return out
            batch = syms[i : i + MAX_SYMBOLS_PER_REQUEST]
            for _ in range(3):  # Webull 在出错信息里点名无效代码：剔掉后重试，剔掉的留给逐只下载（会再报一次错）
                got, err = _fetch_batch(md, batch, category, start_ms)
                bad = set(re.findall(r"INVALID_SYMBOL.*?\[([^\]]+)\]", err or "")[0].replace(" ", "").split(",")) if err and "INVALID_SYMBOL" in err else set()
                if err is None or not bad & set(batch):
                    break
                batch = [s for s in batch if s not in bad]
            if err is not None:
                print(f"daily  第 {i // MAX_SYMBOLS_PER_REQUEST + 1} 批（{batch[0] if batch else '-'}…）出错，改为逐只：{err[:120]}", flush=True)
                continue
            for s in batch:
                bars = sorted(got[s].values(), key=lambda b: b.time)
                out[s] = [b for b in bars if to_ns(b.time) >= start_ns]
            print(f"daily  已取 {len(out)}/{len(symbols)}", flush=True)
    return out


def _fetch_batch(md: WebullMarketData, batch: list[str], category: str, start_ms: int) -> tuple[dict[str, dict], str | None]:
    """一批（≤20 只）往前翻页取日线。返回 ({symbol: {时间: RawBar}}, 出错信息或 None)。"""
    got: dict[str, dict] = {s: {} for s in batch}
    active, end_ms = list(batch), None
    if not batch:
        return got, None
    try:
        while active:
            page = md.get_bars(active, category, "D", MAX_BARS_PER_REQUEST, None, end_ms)
            full, added = [], 0
            for s in active:
                bars = page.get(s, [])
                added += sum(b.time not in got[s] for b in bars)
                got[s].update((b.time, b) for b in bars)
                if len(bars) >= MAX_BARS_PER_REQUEST:
                    full.append(s)
            if not full or not added:
                break
            # 下一页截止到"还没翻完的股票里最晚的最早一根"之前，宁可重叠（按时间去重）也不漏
            end_ms = int(max(min(b.time for b in page[s]) for s in full).timestamp() * 1000) - 1
            if end_ms <= start_ms:
                break
            active = full
    except Exception as exc:  # noqa: BLE001
        return got, str(exc)
    return got, None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--daily", nargs="*", default=UNIVERSE, help="要下日线的股票（默认全部）")
    ap.add_argument("--minute", nargs="*", default=INTRADAY, help="要下 1 分钟线的股票（默认日内股票池）")
    ap.add_argument("--daily-file", type=Path, default=None, help="再加一份日线名单（制表符分隔，第一列 symbol）")
    ap.add_argument("--skip-existing", action="store_true", help="已有数据的跳过")
    args = ap.parse_args()
    if args.daily_file:
        lines = args.daily_file.read_text(encoding="utf-8").splitlines()[1:]
        args.daily = list(dict.fromkeys(list(args.daily) + [ln.split("\t")[0] for ln in lines if ln.strip()]))
    if live_active():
        print("真实下单界面开着（run/live.lock），不下载。")
        return 1

    CATALOG_DIR.mkdir(parents=True, exist_ok=True)
    catalog = ParquetDataCatalog(str(CATALOG_DIR))
    catalog.write_instruments([make_equity(s) for s in sorted(set(args.daily) | set(args.minute))])

    md = WebullMarketData()
    now = datetime.now(timezone.utc)
    failed: list[str] = []
    for job, symbols in (("daily", args.daily), ("minute", args.minute)):
        cfg = JOBS[job]
        start_ns = to_ns(now - timedelta(days=cfg["days"]))
        if args.skip_existing:
            symbols = [s for s in symbols if not (CATALOG_DIR / "data" / "bars" / str(bar_type(s, cfg["step"], cfg["agg"]))).exists()]
        pre = prefetch_daily(md, symbols, start_ns) if job == "daily" else {}
        for sym in symbols:
            t0 = time.time()
            bar_dir = CATALOG_DIR / "data" / "bars" / str(bar_type(sym, cfg["step"], cfg["agg"]))
            if args.skip_existing and bar_dir.exists():
                print(f"{job:6s} {sym:5s}: 已有，跳过")
                continue
            if live_active():
                print("真实下单界面打开了（run/live.lock），停止下载。")
                return 1
            try:
                raw = pre.pop(sym) if sym in pre else fetch_history(md, sym, cfg["timespan"], cfg["length"], start_ns, None, None)
            except Exception as exc:  # 单只出错不影响其他
                failed.append(f"{job}:{sym}")
                print(f"{job:6s} {sym:5s}: 出错，跳过  {str(exc)[:160]}", flush=True)
                continue
            bt = bar_type(sym, cfg["step"], cfg["agg"])
            eq = make_equity(sym)
            now_ns = to_ns(datetime.now(timezone.utc))
            n_fixed = len(FIXED_BARS)
            bars = [to_bar(rb, bt, eq, cfg["length"]) for rb in raw]
            fixed = FIXED_BARS[n_fixed:]
            bars = [b for b in bars if b.ts_event <= now_ns]  # 只保留已经走完的
            if not bars:
                print(f"{job:6s} {sym:5s}: 0 根")
                continue
            if bar_dir.exists():
                shutil.rmtree(bar_dir)
            catalog.write_bars(bars)
            first = datetime.fromtimestamp(bars[0].ts_event / 1e9, timezone.utc)
            last = datetime.fromtimestamp(bars[-1].ts_event / 1e9, timezone.utc)
            note = f"  修正 {len(fixed)} 根高低价矛盾的 K 线" if fixed else ""
            print(f"{job:6s} {sym:5s}: {len(bars):6d} 根  {first:%Y-%m-%d} → {last:%Y-%m-%d %H:%M}Z  ({time.time() - t0:.1f}s){note}", flush=True)
    if failed:
        print(f"\n出错跳过 {len(failed)} 只：{' '.join(failed)}")
    print(f"\n数据目录：{CATALOG_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
