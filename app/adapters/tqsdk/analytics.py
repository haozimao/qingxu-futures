"""封装天勤日收益指标和模拟合约成本读回，仅用于研究。"""

import math

import pandas as pd
from tqsdk import tafunc


def costs(account, symbol):
    try:
        return dict(commission=account.get_commission(symbol), margin=account.get_margin(symbol))
    except Exception:
        return dict(commission=None, margin=None)


def ratios(returns, drawdown, annual, rate):
    s = pd.Series(returns, dtype=float)
    values = dict(
        sharpe=tafunc.get_sharp(s, annual, rate),
        sortino=tafunc.get_sortino(s, annual, rate),
        calmar=tafunc.get_calmar(s, drawdown, annual, rate),
    )
    return {k: float(v) if math.isfinite(v) else None for k, v in values.items()}
