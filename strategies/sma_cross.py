"""双均线趋势
快均线高于慢均线时持有多单，否则空仓；只使用已完成K线。
"""

import os

import pandas as pd
from tqsdk import TargetPosTask, TqApi, TqAuth, TqKq
from tqsdk.ta import MA

SYMBOL = ""  # 青序启动时绑定；独立运行前填写实际期货合约
BAR_SECONDS = 60
fast = 5  # 快均线周期
slow = 20  # 慢均线周期
lots = 1  # 目标手数

if fast < 2 or slow <= fast or slow > 500:
    raise ValueError("均线周期须满足2≤快线＜慢线≤500")
if lots < 1 or lots > 10:
    raise ValueError("手数须在1至10之间")

# 独立运行时设置环境变量；在青序中由本次启动配置选择认证、账户及回测区间。
if not SYMBOL:
    raise ValueError("请先指定交易合约")

with TqApi(
    TqKq(), auth=TqAuth(os.getenv("TQ_USER", "快期账户"), os.getenv("TQ_PASSWORD", "快期密码"))
) as api:
    klines = api.get_kline_serial(SYMBOL, BAR_SECONDS, data_length=slow + 2)
    target_pos = TargetPosTask(api, SYMBOL, offset_priority="今昨,开")
    last_bar = None
    while True:
        api.wait_update()
        current_bar = int(klines.datetime.iloc[-1])
        if current_bar == last_bar or not api.is_serial_ready(klines):
            continue
        fast_ma = MA(klines, fast).ma.iloc[-2]
        slow_ma = MA(klines, slow).ma.iloc[-2]
        if pd.isna(fast_ma) or pd.isna(slow_ma):
            continue
        last_bar = current_bar
        # 天勤原始序列最后一根可能形成中，因此读取倒数第二根的均线。
        target_pos.set_target_volume(lots if fast_ma > slow_ma else 0)
        print(f"完整K线快均线{fast_ma:.2f}，慢均线{slow_ma:.2f}")
