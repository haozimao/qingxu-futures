"""集中维护天勤采集模式和期货委托能力，升级 SDK 时对照官方接口复核。"""

import os


def require_production():
    if os.environ.get("CTPSE_RUN_MODE", "PRODUCTION") != "PRODUCTION":
        raise RuntimeError("实盘采集模式不符合生产要求，请核对 CTPSE_RUN_MODE")


def check_order(values):
    """只允许单腿期货，未支持的指令在审计预占前拒绝。"""
    exchange = values['symbol'].split('.')[0]
    if values.get("offset_leg2", "") != "" or values.get("is_swap_order", False) is not False:
        raise ValueError("单合约任务不支持组合第二腿或移仓指令")
    advanced = values.get("advanced")
    if advanced not in (None, "FAK", "FOK"):
        raise ValueError("委托高级指令仅支持 FAK 或 FOK")
    if advanced == "FOK" and exchange == "CZCE":
        raise ValueError("郑商所期货不支持 FOK")
    if values["limit_price"] is None and exchange not in ("DCE", "CZCE", "GFEX"):
        raise ValueError("当前交易所不支持普通市价委托，请使用数值限价")
    return advanced


# SDK 异常类别单独维护，避免错误正文变化影响分类或泄露认证信息。
FAULT_CODES = {
    'TqRiskRuleError': 'sdk_risk',
    'TqBacktestPermissionError': 'permission',
    'TqTimeoutError': 'timeout',
    'TqContextManagerError': 'sdk_context',
}
