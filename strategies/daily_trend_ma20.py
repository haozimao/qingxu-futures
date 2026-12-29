"""日线方向 · 15分钟均线突破
上一完整日线过滤方向，15分钟新穿越开仓；均线或方向失效退出，不加仓，允许隔夜。
启动不追溯旧信号；先平后反手，退出后等待新的穿越。
"""

import os
from datetime import date, time

import pandas as pd
from tqsdk import TargetPosTask, TqApi, TqAuth, TqKq
from tqsdk.ta import MA
from tqsdk.tafunc import time_to_datetime

SYMBOL = ""  # 青序启动时绑定；独立运行前填写实际期货合约
BAR_SECONDS = 900
daily_fast = 5  # 日线快均线周期
daily_slow = 20  # 日线方向均线周期
entry_period = 20  # 15分钟入场及退出均线周期
lots = 1  # 单次目标手数，不加仓

if daily_fast < 2 or daily_slow <= daily_fast or daily_slow > 500:
    raise ValueError("日线周期须满足2≤快线＜慢线≤500")
if entry_period < 2 or entry_period > 500:
    raise ValueError("15分钟均线周期须在2至500之间")
if lots < 1 or lots > 10:
    raise ValueError("手数须在1至10之间")


def trading_date_at(stamp, calendar):
    """按公开交易日历识别交易日：夜盘归下一交易日，跨凌晨及周末同样处理。"""
    moment = time_to_datetime(stamp)
    candidates = calendar.loc[calendar.trading, "date"].dt.date
    if moment.time() >= time(18):
        candidates = candidates[candidates > moment.date()]
    else:
        candidates = candidates[candidates >= moment.date()]
    if candidates.empty:
        raise ValueError("交易日历未覆盖当前K线日期")
    return candidates.iloc[0]


if not SYMBOL:
    raise ValueError("请先指定交易合约")

with TqApi(
    TqKq(), auth=TqAuth(os.getenv("TQ_USER", "快期账户"), os.getenv("TQ_PASSWORD", "快期密码"))
) as api:
    klines = api.get_kline_serial(SYMBOL, BAR_SECONDS, data_length=entry_period + 2)
    daily = api.get_kline_serial(SYMBOL, 86400, data_length=daily_slow + 1)
    position = api.get_position(SYMBOL)
    target_pos = TargetPosTask(api, SYMBOL, offset_priority="今昨,开")
    # 从回放或实时的实际K线日期取得日历，不使用电脑今天的日期替代回测时间。
    year = time_to_datetime(int(klines.datetime.iloc[-1])).year
    calendar = api.get_trading_calendar(date(year, 1, 1), date(year, 12, 31))
    last_bar = int(klines.datetime.iloc[-1])
    target = 0
    while True:
        api.wait_update()
        current_bar = int(klines.datetime.iloc[-1])
        if current_bar == last_bar:
            continue
        if not api.is_serial_ready(klines) or not api.is_serial_ready(daily):
            continue
        current_year = time_to_datetime(current_bar).year
        if current_year != year:
            year = current_year
            calendar = api.get_trading_calendar(date(year, 1, 1), date(year, 12, 31))
        # 当前年最后一个夜盘才尝试扩展窗口，未发布时停止，不推算新年交易日。
        try:
            trading_day = trading_date_at(current_bar, calendar)
        except ValueError:
            calendar = api.get_trading_calendar(date(year, 1, 1), date(year + 1, 1, 15))
            trading_day = trading_date_at(current_bar, calendar)
        # 主周期先更新而日线尚未推进时继续等待，不提前消耗这次信号。
        if time_to_datetime(int(daily.datetime.iloc[-1])).date() < trading_day:
            continue
        completed_daily = daily.loc[daily.datetime > 0].copy()
        completed_daily = completed_daily.loc[
            completed_daily.datetime.map(lambda value: time_to_datetime(int(value)).date() < trading_day)
        ]
        if len(completed_daily) < daily_slow:
            continue
        day_close = completed_daily.close.iloc[-1]
        day_fast = MA(completed_daily, daily_fast).ma.iloc[-1]
        day_slow = MA(completed_daily, daily_slow).ma.iloc[-1]
        averages = MA(klines, entry_period).ma
        price, previous = klines.close.iloc[-2], klines.close.iloc[-3]
        average, previous_average = averages.iloc[-2], averages.iloc[-3]
        if any(
            pd.isna(value)
            for value in (day_close, day_fast, day_slow, price, previous, average, previous_average)
        ):
            continue
        last_bar = current_bar
        long_allowed = day_close > day_fast and day_close > day_slow
        short_allowed = day_close < day_slow
        cross_up = previous <= previous_average and price > average
        cross_down = previous >= previous_average and price < average
        if target > 0:
            if not long_allowed or price <= average:
                target = 0
        elif target < 0:
            if not short_allowed or price >= average:
                target = 0
        elif position.pos != 0:
            continue  # 旧方向尚未平仓确认，不开反向仓。
        elif long_allowed and cross_up:
            target = lots
        elif short_allowed and cross_down:
            target = -lots
        target_pos.set_target_volume(target)
        print(
            f"日收{day_close:.2f}，日MA{daily_fast}={day_fast:.2f}、MA{daily_slow}={day_slow:.2f}；15分收{price:.2f}、MA{entry_period}={average:.2f}；目标{target}手"
        )
