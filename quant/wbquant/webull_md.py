"""Webull 香港 OpenAPI 的只读行情封装（同步）。

只提供两种查询：历史/最新 K 线、快照。所有请求都经过 safety.check_request_path。
密钥只在内存里使用，不打印、不落盘；token 存在 quant/.secrets/webull_token/。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from wbquant import safety  # noqa: F401  (导入即安装交易模块拦截)
from wbquant.safety import check_request_path

from webull.core.client import ApiClient
from webull.data.data_client import DataClient

QUANT_DIR = Path(__file__).resolve().parents[1]
PROJECT_DIR = QUANT_DIR.parent
KEY_FILE = PROJECT_DIR / "api key.md"
TOKEN_DIR = QUANT_DIR / ".secrets" / "webull_token"
PROD_HOST = "api.webull.hk"
MAX_BARS_PER_REQUEST = 1200
MAX_SYMBOLS_PER_REQUEST = 20  # 2026-12-11 实测：超过 20 只返回 417 "symbols size must be between 1 and 20"

log = logging.getLogger(__name__)


class GuardedApiClient(ApiClient):
    """在签名、发送之前检查请求路径。"""

    def get_response(self, api_request):
        # SDK 把请求路径存在 action_name 里（get_uri_pattern 恒为 None）；get_url 是实际发出的路径+查询串
        path = api_request.get_action_name()
        check_request_path(path)
        if not str(api_request.get_url()).split("?", 1)[0] == path:
            raise safety.ForbiddenRequestError(f"request url does not match checked path {path!r}")
        return super().get_response(api_request)


def load_credentials() -> tuple[str, str]:
    """优先读环境变量 WEBULL_APP_KEY / WEBULL_APP_SECRET；否则读 api key.md 中 key / secret 的下一行。"""
    key, secret = os.getenv("WEBULL_APP_KEY"), os.getenv("WEBULL_APP_SECRET")
    if key and secret:
        return key, secret
    lines = [line.strip() for line in KEY_FILE.read_text(encoding="utf-8").splitlines()]
    found: dict[str, str] = {}
    for i, line in enumerate(lines):
        if line.lower() in ("key", "secret"):
            found[line.lower()] = next((x for x in lines[i + 1:] if x), "")
    if not found.get("key") or not found.get("secret"):
        raise RuntimeError("Webull credentials not found (env vars or api key.md)")
    return found["key"], found["secret"]


@dataclass(frozen=True)
class RawBar:
    """Webull 返回的一根 K 线，保持原始字符串价格。time 是这根 K 线的开始时间（UTC）。"""

    symbol: str
    time: datetime
    open: str
    high: str
    low: str
    close: str
    volume: str
    session: str


def parse_time(raw: str) -> datetime:
    return datetime.strptime(raw, "%Y-%m-%dT%H:%M:%S.%f%z")


class WebullMarketData:
    """线程安全的只读行情客户端，带简单限速与重试。"""

    def __init__(self, min_interval_s: float = 0.15, max_retries: int = 3) -> None:
        self._min_interval_s = min_interval_s  # 约 400 次/分钟，低于官方 600 次/分钟
        self._max_retries = max_retries
        self._lock = threading.Lock()
        self._last_call = 0.0
        self._md = None

    def _client(self):
        if self._md is None:
            key, secret = load_credentials()
            TOKEN_DIR.mkdir(parents=True, exist_ok=True)
            os.chmod(TOKEN_DIR.parent, 0o700)
            api = GuardedApiClient(key, secret, "hk", connect_timeout=5, timeout=20, token_check_duration_seconds=300)
            api.add_endpoint("hk", PROD_HOST)
            api.set_token_dir(str(TOKEN_DIR))
            # SDK 出错时会整段打印请求对象；关掉它的日志，错误由 _call 的重试逻辑统一处理
            api.set_stream_logger(log_level=logging.CRITICAL)
            logging.getLogger("webull").setLevel(logging.CRITICAL)
            self._md = DataClient(api).market_data
        return self._md

    def _call(self, fn_name: str, **kwargs) -> dict:
        last_exc: Exception | None = None
        for attempt in range(self._max_retries):
            with self._lock:
                wait = self._last_call + self._min_interval_s - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                self._last_call = time.monotonic()
                try:
                    resp = getattr(self._client(), fn_name)(**kwargs)
                except safety.ForbiddenRequestError:
                    raise
                except Exception as exc:  # 网络抖动等
                    last_exc = exc
                    resp = None
            if resp is not None:
                if resp.status_code == 200:
                    return resp.json()
                last_exc = RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
                if resp.status_code not in (429, 500, 502, 503, 504):
                    break
            time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"Webull {fn_name} failed: {last_exc}")

    def get_bars(
        self,
        symbols: list[str],
        category: str,
        timespan: str,
        count: int = 200,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> dict[str, list[RawBar]]:
        """返回 {symbol: [RawBar, ...]}，按时间从旧到新排列。超过 20 只自动分批请求。"""
        symbols = list(dict.fromkeys(symbols))  # 去重、保持顺序
        out: dict[str, list[RawBar]] = {}
        for i in range(0, len(symbols), MAX_SYMBOLS_PER_REQUEST):
            payload = self._call(
                "get_batch_history_bar",
                symbols=symbols[i : i + MAX_SYMBOLS_PER_REQUEST],
                category=category,
                timespan=timespan,
                count=str(min(count, MAX_BARS_PER_REQUEST)),
                start_time=start_ms,
                end_time=end_ms,
            )
            out.update(self._parse_bars(payload))
        return out

    @staticmethod
    def _parse_bars(payload: dict) -> dict[str, list[RawBar]]:
        out: dict[str, list[RawBar]] = {}
        for item in payload.get("result", []):
            sym = item.get("symbol")
            delay = item.get("delay_minutes")
            if delay not in (0, None):
                log.warning("Webull reports %s bars delayed by %s minutes", sym, delay)
            bars = [
                RawBar(
                    symbol=sym,
                    time=parse_time(b["time"]),
                    open=b["open"],
                    high=b["high"],
                    low=b["low"],
                    close=b["close"],
                    volume=b["volume"],
                    session=b.get("trading_session") or "",
                )
                for b in item.get("result") or []
            ]
            bars.sort(key=lambda b: b.time)
            out[sym] = bars
        return out

    def get_snapshot(self, symbols: list[str], category: str) -> list[dict]:
        payload = self._call("get_snapshot", symbols=symbols, category=category, extend_hour_required=True)
        return payload if isinstance(payload, list) else payload.get("result", [])
