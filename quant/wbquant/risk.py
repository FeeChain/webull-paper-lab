"""Nautilus 风控配置，模拟盘和回测共用。

所有订单都在本机模拟成交、不发给任何券商，所以下单速率不设实际限制。
Nautilus 默认每秒最多提交 100 笔订单，超过的直接拒绝（2026-12-12 发现：回测里 100 只以上的等权组合被拒了几千笔；
模拟盘 39 个 agent 共用一个风控，9:35 同时建仓或调仓时也会超过 100 笔）。其他风控检查保持默认。
模拟盘节点（LiveNode）只接受 LiveRiskEngineConfig，回测引擎用 RiskEngineConfig，两者字段相同。
"""

from __future__ import annotations

from nautilus_trader.live import LiveRiskEngineConfig
from nautilus_trader.risk import RiskEngineConfig

ORDER_RATE = "1000000/00:00:01"


def risk_engine_config() -> RiskEngineConfig:
    """回测引擎用。"""
    return RiskEngineConfig(max_order_submit_rate=ORDER_RATE, max_order_modify_rate=ORDER_RATE)


def live_risk_engine_config() -> LiveRiskEngineConfig:
    """模拟盘节点用。"""
    return LiveRiskEngineConfig(max_order_submit_rate=ORDER_RATE, max_order_modify_rate=ORDER_RATE)
