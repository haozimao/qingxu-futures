"""只核对显式本地依赖摘要。仅为已审查的内置源码记录白名单指标。"""

import ast
import hashlib
import math
from numbers import Real

TEMPLATES = {
    '738ec90728461cd671c4c841c77a5f6c2d2a1d8df785f1fd46256a7b6fac6548': 'kama_atr',
    '608f4e53f498bc3c4fda12df9c524df3bf0f64f287fa6988d100da68ffdb0d39': 'channel_breakout',
    '922a366d9610ce37f018f9ada29d4cb07e5e36a9c84903da7fc10a8409db5337': 'daily_trend_ma20',
    '2694371552c268ac496f0106b37a94a8e1867d34bb8bf927161ab5fa24e691ff': 'sma_cross',
    '49789a3403462604a585ee28a8b2967983c73d9e5eafd2bdb0bedd0b0e26d1ff': 'channel_breakout',
    '84935e9c9f7c5c0d8639968da60eba221f8a690631b13df5aa19423e619053ea': 'daily_trend_ma20',
    'b8d0e24841424c99606ad39fcad469c0ed6797d0407c73098416bd788afa263c': 'sma_cross',
}
FIELDS = {
    "kama_atr": "price kama atr_short atr_long atr_ratio lots",
    "sma_cross": "fast_ma slow_ma",
    "channel_breakout": "high low price",
    "daily_trend_ma20": "day_close day_fast day_slow previous previous_average price average",
}


def template(source):
    return TEMPLATES.get(hashlib.sha256(source.encode()).hexdigest())


def inputs(name, values):
    return {
        key: float(values[key])
        for key in FIELDS.get(name, "").split()
        if isinstance(values.get(key), Real) and math.isfinite(values[key])
    }


def digest(root, name):
    path = root / (name + '.py')
    if (
        name.isidentifier()
        and path.is_file()
        and not path.is_symlink()
        and path.stat().st_size <= 1024 * 1024
    ):
        return hashlib.sha256(path.read_bytes()).hexdigest()
    return None


def dependencies(root, tree):
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or '')
    return {n: value for n in sorted(names) if (value := digest(root, n))}


def changed(root, saved):
    return [n for n, value in saved.items() if digest(root, n) != value]
