"""模拟账户账本：每个 agent 一个 JSON 状态文件 + 一个只追加的成交流水。进程重启后从这里恢复现金和持仓。

- 状态文件 <agent>.json：现金、各股票持仓数量与平均成本、累计费用。每次成交后先写临时文件再改名（原子替换），
  断电或被中断时不会留下写了一半的文件。
- 流水文件 <agent>.ledger.jsonl：每笔成交一行，只追加不修改，可以用来核对状态文件。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path


@dataclass
class Holding:
    qty: int
    avg_px: float


@dataclass
class PaperLedger:
    path: Path
    start_cash: float
    cash: float
    positions: dict[str, Holding] = field(default_factory=dict)
    fees: float = 0.0
    n_fills: int = 0
    created_utc: str = ""

    @classmethod
    def open(cls, path: Path, start_cash: float) -> "PaperLedger":
        """有状态文件就读取，没有就按起始资金新建。"""
        path = Path(path)
        if path.exists():
            d = json.loads(path.read_text(encoding="utf-8"))
            return cls(
                path=path,
                start_cash=d["start_cash"],
                cash=d["cash"],
                positions={s: Holding(h["qty"], h["avg_px"]) for s, h in d.get("positions", {}).items()},
                fees=d.get("fees", 0.0),
                n_fills=d.get("n_fills", 0),
                created_utc=d.get("created_utc", ""),
            )
        led = cls(path=path, start_cash=start_cash, cash=start_cash, created_utc=datetime.now(timezone.utc).isoformat())
        led.save()
        return led

    @property
    def journal_path(self) -> Path:
        return self.path.with_suffix(".ledger.jsonl")

    def qty(self, symbol: str) -> int:
        h = self.positions.get(symbol)
        return h.qty if h else 0

    def apply_fill(self, symbol: str, side: str, qty: int, price: float, commission: float, ts_ns: int, order_id: str) -> None:
        if qty <= 0:
            raise ValueError("fill quantity must be positive")
        h = self.positions.get(symbol, Holding(0, 0.0))
        if side == "BUY":
            new_qty = h.qty + qty
            h = Holding(new_qty, (h.avg_px * h.qty + price * qty) / new_qty)
            self.cash -= price * qty + commission
        elif side == "SELL":
            if qty > h.qty:
                raise ValueError(f"cannot sell {qty} {symbol}: only {h.qty} held (no shorting)")
            h = Holding(h.qty - qty, h.avg_px)
            self.cash += price * qty - commission
        else:
            raise ValueError(f"unknown side {side}")
        if h.qty:
            self.positions[symbol] = h
        else:
            self.positions.pop(symbol, None)
        self.fees += commission
        self.n_fills += 1
        row = {
            "ts": ts_ns,
            "time_utc": datetime.fromtimestamp(ts_ns / 1e9, timezone.utc).isoformat(),
            "order_id": order_id,
            "symbol": symbol,
            "side": side,
            "qty": qty,
            "price": price,
            "commission": round(commission, 6),
            "cash_after": round(self.cash, 6),
            "qty_after": h.qty,
        }
        with self.journal_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "start_cash": self.start_cash,
            "cash": self.cash,
            "positions": {s: {"qty": h.qty, "avg_px": h.avg_px} for s, h in sorted(self.positions.items())},
            "fees": self.fees,
            "n_fills": self.n_fills,
            "created_utc": self.created_utc,
            "updated_utc": datetime.now(timezone.utc).isoformat(),
        }
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def replay_journal(self) -> tuple[float, dict[str, int]]:
        """按流水从头重算现金和持仓，用来核对状态文件。"""
        cash, pos = self.start_cash, {}
        if self.journal_path.exists():
            for line in self.journal_path.read_text(encoding="utf-8").splitlines():
                r = json.loads(line)
                sign = 1 if r["side"] == "BUY" else -1
                pos[r["symbol"]] = pos.get(r["symbol"], 0) + sign * r["qty"]
                cash -= sign * r["price"] * r["qty"] + r["commission"]
        return cash, {s: q for s, q in pos.items() if q}
