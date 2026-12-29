"""KAMA 日线趋势 · ATR 动态仓位
用上一完整日线判断多空，按长短期真实波幅调整目标净仓，绝对值限制在 1 至 3 手。
"""

import os

import numpy as np
from tqsdk import TargetPosTask, TqApi, TqAuth, TqKq
from tqsdk.ta import ATR

SYMBOL = ""  # 青序启动时绑定；独立运行前填写实际期货合约
BAR_SECONDS = 86400
length = 10  # KAMA 效率周期
fast = 2  # KAMA 快周期
slow = 30  # KAMA 慢周期
short_period = 14  # 短期 ATR 天数
long_period = 60  # 长期 ATR 天数
max_lots = 3  # 最大目标手数（1 至 3）

if length < 2 or length > 500:
    raise ValueError("KAMA 效率周期须在 2 至 500 之间")
if fast < 1 or slow <= fast or slow > 500:
    raise ValueError("KAMA 周期须满足 1≤快线＜慢线≤500")
if short_period < 1 or long_period <= short_period or long_period > 500:
    raise ValueError("ATR 周期须满足 1≤短期＜长期≤500")
if max_lots < 1 or max_lots > 3:
    raise ValueError("最大目标手数须为 1 至 3 的整数")
if type(max_lots) is not int:
    raise ValueError("最大目标手数须为整数")
if not SYMBOL:
    raise ValueError("请先指定交易合约")


def calculate_kama(close):
    """按原程序以第 length 根收盘初始化，零路径长度时沿用上值。"""
    path = close.diff().abs().rolling(length).sum()
    efficiency = close.diff(length).abs() / path.where(path > 0)
    quick, base = 2 / (fast + 1), 2 / (slow + 1)
    smoothing = (efficiency * (quick - base) + base) ** 2
    value = close.iloc[length - 1]
    for weight, price in zip(smoothing.to_numpy()[length:], close.to_numpy()[length:]):
        if np.isfinite(weight):
            value = weight * price + (1 - weight) * value
    return value


with TqApi(
    TqKq(), auth=TqAuth(os.getenv("TQ_USER", "快期账户"), os.getenv("TQ_PASSWORD", "快期密码"))
) as api:
    daily = api.get_kline_serial(SYMBOL, BAR_SECONDS, data_length=2001)
    target_pos = TargetPosTask(api, SYMBOL, offset_priority="今昨,开")
    last_day = 0
    while True:
        api.wait_update()
        today = daily.datetime.iloc[-1]
        if not api.is_serial_ready(daily) or not np.isfinite(today) or today <= last_day:
            continue
        # 剔除上市前填充行，不跨越中间缺口；形成中日线只用于确认上一日结束。
        closed = daily.iloc[:-1]
        start = (closed.datetime > 0).to_numpy().argmax()
        bars = closed.iloc[start:]
        if len(bars) < max(length + 1, long_period):
            continue
        if not (
            (bars.datetime > 0).all()
            and bars.datetime.diff().iloc[1:].gt(0).all()
            and bars.datetime.iloc[-1] < today
            and np.isfinite(bars[["high", "low", "close"]].to_numpy()).all()
            and bars.close.between(bars.low, bars.high).all()
        ):
            continue
        # 官方 TR 的第一行缺前收，按原程序取当日高低差，再对两个窗口做简单平均。
        tr = ATR(bars, long_period).tr.copy()
        tr.iloc[0] = bars.high.iloc[0] - bars.low.iloc[0]
        atr_short = tr.iloc[-short_period:].mean()
        atr_long = tr.iloc[-long_period:].mean()
        if not (atr_short > 0 and atr_long > 0):
            continue
        atr_ratio = atr_short / atr_long
        lots = max(1, int(max_lots * min(1.0, 1.0 / atr_ratio)))
        kama = calculate_kama(bars.close)
        price = bars.close.iloc[-1]
        target = lots if price > kama else -lots
        target_pos.set_target_volume(target)
        last_day = today
        print(f"日收 {price:.2f}，KAMA {kama:.2f}，ATR 比 {atr_ratio:.3f}，目标净仓 {target} 手")
