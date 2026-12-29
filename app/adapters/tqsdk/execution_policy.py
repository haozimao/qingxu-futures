"""默认遵循 SDK 拆单语义，所有实际报单仍逐笔受限。"""

import inspect

from tqsdk.lib import TargetPosTask

from ..tianqin import Gateway


def target_options(args: tuple, kwargs: dict, symbol: str, quote, mode: str) -> tuple[tuple, dict]:
    bound = inspect.signature(TargetPosTask).bind(*args, **kwargs)
    bound.apply_defaults()
    values = bound.arguments
    if values["symbol"] != symbol:
        raise RuntimeError("脚本交易合约与本次明确选择不一致")
    minimum, maximum = Gateway.order_limits(quote, "OPEN")
    close_min, close_max = Gateway.order_limits(quote, "CLOSE")
    maximum = min(maximum, close_max)
    lower, upper = values["min_volume"], values["max_volume"]
    if lower is None and upper is None and mode == "contract":
        values.update(min_volume=max(minimum, close_min), max_volume=maximum)
    elif upper is not None and upper > maximum:
        raise RuntimeError("委托手数拆单上限超过合约实际限制，请降低max_volume")
    return bound.args, bound.kwargs


def flatten_options(quote) -> dict:
    """独立控制器只能平仓。固定整批上限，余量由官方调仓器处理。"""
    _, maximum = Gateway.order_limits(quote, "CLOSE")
    options = {"offset_priority": "今昨", "support_open_min_volume": True}
    # SDK 在接收零目标前也会检查拆单参数与最小开仓量。
    if (getattr(quote, "open_min_limit_order_volume", 0) or 0) <= maximum:
        options.update(min_volume=maximum, max_volume=maximum)
    return options


def target_gap(target, position, quote):
    """报告最近目标和已确认净仓的差距。无法只靠差额认定控制器已结束。"""
    minimum = getattr(quote, 'open_min_limit_order_volume', None)
    minimum = minimum if isinstance(minimum, (int, float)) and 0 < minimum <= 1e9 else None
    delta = target - position['net']
    below = bool(minimum and 0 < abs(delta) < minimum and position['net'] * delta >= 0)
    return dict(target=target, net=position['net'], delta=delta, minimum=minimum, below_open_min=below)
