"""通道突破
完整K线收盘突破此前N根最高价时做多，跌破此前N根最低价时退出，其余保持持仓。
"""

import os

import pandas as pd
from tqsdk import TargetPosTask, TqApi, TqAuth, TqKq
from tqsdk.tafunc import hhv, llv

SYMBOL = ""  # 青序启动时绑定；独立运行前填写实际期货合约
BAR_SECONDS = 60
lookback = 20  # 通道回看周期
lots = 1  # 目标手数

if lookback < 3 or lookback > 500:
    raise ValueError("通道周期须在3至500之间")
if lots < 1 or lots > 10:
    raise ValueError("手数须在1至10之间")

if not SYMBOL:
    raise ValueError("请先指定交易合约")

with TqApi(
    TqKq(), auth=TqAuth(os.getenv("TQ_USER", "快期账户"), os.getenv("TQ_PASSWORD", "快期密码"))
) as api:
    klines = api.get_kline_serial(SYMBOL, BAR_SECONDS, data_length=lookback + 2)
    target_pos = TargetPosTask(api, SYMBOL, offset_priority="今昨,开")
    last_bar = None
    while True:
        api.wait_update()
        current_bar = int(klines.datetime.iloc[-1])
        if current_bar == last_bar or not api.is_serial_ready(klines):
            continue
        # shift(1)把突破柱排除在通道基准之外；-2排除尚在形成中的末根。
        high = hhv(klines.high.shift(1), lookback).iloc[-2]
        low = llv(klines.low.shift(1), lookback).iloc[-2]
        price = klines.close.iloc[-2]
        if any(pd.isna(value) for value in (high, low, price)):
            continue
        last_bar = current_bar
        if price > high:
            target_pos.set_target_volume(lots)
            print(f"收盘{price:.2f}突破通道上沿{high:.2f}，目标多头{lots}手")
        elif price < low:
            target_pos.set_target_volume(0)
            print(f"收盘{price:.2f}跌破通道下沿{low:.2f}，目标空仓")
