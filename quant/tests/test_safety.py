"""只读护栏的离线测试：不发任何网络请求。"""

import importlib
import re
from pathlib import Path

import pytest

from wbquant import safety
from wbquant.webull_md import GuardedApiClient
from webull.core.request import ApiRequest

QUANT_DIR = Path(__file__).resolve().parents[1]

TRADE_PATHS = [
    "/trading/orders/place",
    "/trading/orders/replace",
    "/trading/orders/cancel",
    "/trading/orders/preview",
    "/trading/accounts/list",
    "/trading/assets/balances/get",
    "/trading/assets/positions/list",
]


def test_importing_trade_module_is_blocked():
    with pytest.raises(ImportError, match="blocked"):
        importlib.import_module("webull.trade")
    with pytest.raises(ImportError, match="blocked"):
        importlib.import_module("webull.trade.trade_client")


@pytest.mark.parametrize("path", TRADE_PATHS)
def test_non_market_data_paths_are_rejected(path):
    with pytest.raises(safety.ForbiddenRequestError):
        safety.check_request_path(path)


@pytest.mark.parametrize("path", TRADE_PATHS)
def test_guarded_client_rejects_before_network(path, monkeypatch):
    client = GuardedApiClient("dummy-key", "dummy-secret", "hk")
    sent = []
    monkeypatch.setattr(client, "_implementation_of_do_action", lambda *a, **k: sent.append(a))
    with pytest.raises(safety.ForbiddenRequestError):
        client.get_response(ApiRequest(path, version="v3", method="POST", body_params={}))
    assert sent == []  # 请求在发出前就被拒绝


def test_market_data_paths_are_allowed():
    safety.check_request_path("/market-data/stocks/bars/list")
    safety.check_request_path("/market-data/stocks/snapshots/list")


def test_guarded_client_lets_real_market_data_request_through(monkeypatch):
    """用 SDK 真实的请求对象确认：行情请求能通过护栏到达发送层（发送层被替身截住，不联网）。"""
    from webull.data.request.get_batch_historical_bars_request import BatchHistoricalBarsRequest

    client = GuardedApiClient("dummy-key", "dummy-secret", "hk")
    sent = []

    def fake_send(req):
        sent.append(req.get_action_name())
        return 200, {}, b"{}", None, None

    monkeypatch.setattr(client, "_implementation_of_do_action", fake_send)
    client.get_response(BatchHistoricalBarsRequest())
    assert sent == ["/market-data/stocks/bars/list"]


def test_sdk_request_objects_expose_path_via_action_name():
    """护栏依赖的字段：如果 SDK 升级改了存放路径的位置，这条测试会先失败。"""
    from webull.data.request.get_batch_historical_bars_request import BatchHistoricalBarsRequest

    assert BatchHistoricalBarsRequest().get_action_name() == "/market-data/stocks/bars/list"
    assert ApiRequest("/trading/orders/place").get_action_name() == "/trading/orders/place"


def test_no_trading_code_in_project():
    """静态扫描：量化代码里不能出现交易模块导入或交易接口路径。"""
    offenders = []
    pattern = re.compile(r"(from|import)\s+webull\.trade|['\"]/trading/|TradeClient|place_order")
    for f in list((QUANT_DIR / "wbquant").rglob("*.py")) + list((QUANT_DIR / "scripts").rglob("*.py")):
        if f.name == "safety.py":
            continue
        if pattern.search(f.read_text(encoding="utf-8")):
            offenders.append(str(f.relative_to(QUANT_DIR)))
    assert offenders == []


def test_every_webull_client_goes_through_the_allowlist():
    """用户只有一个 API key（2026-12-11）：一旦开了交易权限，券商侧不再拦截，quant/ 只靠代码层护栏。
    所以只允许 GuardedApiClient 发请求，只允许两个文件读取 key。"""
    raw_client = re.compile(r"(?<!Guarded)ApiClient\(")
    key_access = re.compile(r"api key\.md|WEBULL_APP_SECRET")
    key_readers = {"wbquant/webull_md.py", "scripts/check_market_data.py"}
    for f in list((QUANT_DIR / "wbquant").rglob("*.py")) + list((QUANT_DIR / "scripts").rglob("*.py")):
        rel = f.relative_to(QUANT_DIR).as_posix()
        text = f.read_text(encoding="utf-8")
        assert not raw_client.search(text), f"{rel} builds a Webull ApiClient without the path allowlist"
        if key_access.search(text):
            assert rel in key_readers, f"{rel} reads the Webull key; only {sorted(key_readers)} may"


def test_quant_never_imports_the_live_trading_code():
    """真实下单代码在 webull-lab/live/，模拟盘只能读它留下的标记文件（wbquant/livelock.py），不能导入它。"""
    pattern = re.compile(r"(from|import)\s+livetrade|live/livetrade")
    for f in list((QUANT_DIR / "wbquant").rglob("*.py")) + list((QUANT_DIR / "scripts").rglob("*.py")):
        assert not pattern.search(f.read_text(encoding="utf-8")), f"{f.relative_to(QUANT_DIR)} references live trading code"
