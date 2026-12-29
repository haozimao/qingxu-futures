"""交易网关和账户风控共享的快照字段，不复制或转换 SDK 动态对象。"""

from typing import NotRequired, TypedDict


class AccountSnapshot(TypedDict):
    account: dict
    orders: list[dict]
    trades: list[dict]
    positions: list[dict]
    day_filled: NotRequired[int]
    strategy_symbols: NotRequired[list[str]]
    pending_sync: NotRequired[bool]


class PositionSnapshot(TypedDict):
    long: int
    short: int
    net: int
    today: int
    history: int
    short_today: int
    short_history: int
