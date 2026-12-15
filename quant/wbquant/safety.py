"""量化项目的只读护栏：在本进程里让"向 Webull 下单"这件事在代码层面不可能发生。

两道闸：
1. 导入拦截：任何代码导入 webull.trade（SDK 的交易模块）都会直接报错。
2. 路径白名单：所有发往 Webull 的请求在签名之前检查路径，只放行行情和 token 请求。

券商侧目前还有一道：API key 只勾选了"行情"权限。但用户只能有一个 key（2026-12-11 确认），
以后若为测试真实下单开了交易权限，这一道就没有了，quant/ 只靠这里的两道闸和测试里的静态扫描。
"""

from __future__ import annotations

import importlib.abc
import sys

BLOCKED_MODULE_PREFIX = "webull.trade"

# 只放行这几条路径；其余一律在发出前拒绝。
ALLOWED_PATHS = frozenset(
    {
        "/market-data/stocks/bars/list",
        "/market-data/stocks/snapshots/list",
        # SDK 自动获取/校验/刷新 token 用到的路径
        "/openapi/config",  # GET：读取"是否需要 token 校验"的配置
        "/auth/tokens/create",
        "/auth/tokens/check",
        "/openapi/auth/token/refresh",
    }
)


class ForbiddenRequestError(RuntimeError):
    """尝试发出不在白名单里的请求。"""


class _BlockTradeModules(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == BLOCKED_MODULE_PREFIX or fullname.startswith(BLOCKED_MODULE_PREFIX + "."):
            raise ImportError(f"blocked: {fullname} is not allowed in the quant project (market data only)")
        return None


def install_import_guard() -> None:
    """安装导入拦截（重复调用无副作用）。如果交易模块已经被导入，直接报错。"""
    if not any(isinstance(f, _BlockTradeModules) for f in sys.meta_path):
        sys.meta_path.insert(0, _BlockTradeModules())
    loaded = [m for m in sys.modules if m == BLOCKED_MODULE_PREFIX or m.startswith(BLOCKED_MODULE_PREFIX + ".")]
    if loaded:
        raise RuntimeError(f"trading modules already imported: {loaded}")


def check_request_path(path: str) -> None:
    """请求路径不在白名单里就抛错。"""
    if path not in ALLOWED_PATHS:
        raise ForbiddenRequestError(f"request to {path!r} is not in the market-data allowlist")


install_import_guard()
