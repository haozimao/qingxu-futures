"""物理编号贯穿 SDK、审计和成交，别名只用于当前策略的查询和撤单。"""

import uuid
from collections.abc import Iterator, Mapping
from typing import Any


class OrderIds:
    def __init__(self, prefix: str):
        self.prefix = prefix
        self.aliases: dict[str, str] = {}

    def resolve(self, key: str) -> str:
        return self.aliases.get(key, key)

    def allocate(self, key: str | None, issued: dict) -> str:
        if key and (not isinstance(key, str) or key.startswith("QT_")):
            raise ValueError("自定义委托编号须为字符串，QT_ 前缀保留给平台")
        if key and (key in self.aliases and self.aliases[key] in issued):
            raise RuntimeError("检测到重复委托编号，禁止重复下单")
        oid = self.prefix + uuid.uuid4().hex[:12]
        if oid in issued:
            raise RuntimeError("检测到重复委托编号，禁止重复下单")
        return oid


class OrderView(Mapping[str, Any]):
    """保留动态引用。按别名或真实编号查同一对象，遍历时每笔只出现一次。"""

    def __init__(self, orders: Mapping[str, Any], ids: OrderIds):
        self.orders = orders
        self.ids = ids

    def __getitem__(self, key: str) -> Any:
        return self.orders[self.ids.resolve(key)]

    def __iter__(self) -> Iterator[str]:
        return iter(self.orders)

    def __len__(self) -> int:
        return len(self.orders)

    def __getattr__(self, key: str) -> Any:
        return getattr(self.orders, key)
