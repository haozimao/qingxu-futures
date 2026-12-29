"""独立天勤原生参考页：仅订阅行情、绘制均线，不载入策略或交易执行器。"""

import os
import time

from tqsdk import TqApi, TqAuth, TqKq, ta

from ..secrets import load


def serve(stop_requested, ready, symbol='KQ.m@SHFE.rb', port=9876):
    """沿用快期模拟账户提供原生只读视图；实盘凭据不参与此进程。"""
    # SDK插件环境变量可能改写账户和监听地址；只在独立参考进程内清除它们。
    for key in list(os.environ):
        if key.startswith('TQ_'):
            os.environ.pop(key)
    login = load()
    api = None
    try:
        api = TqApi(
            account=TqKq(),
            auth=TqAuth(login['username'], login['password']),
            web_gui=f'http://127.0.0.1:{port}',
            debug=False,
            disable_print=True,
        )
        api.get_quote(symbol)  # 订阅行情，让原生页面显示报价及合约信息。
        frames = [api.get_kline_serial(symbol, seconds, data_length=510) for seconds in (900, 86400)]
        for frame in frames:
            frame['MA5'] = ta.MA(frame, 5).ma
            frame['MA20'] = ta.MA(frame, 20).ma
        api.wait_update(deadline=time.time() + 0.25)
        ready()
        while not stop_requested():
            api.wait_update(deadline=time.time() + 0.25)
            for frame in frames:
                if api.is_changing(frame):
                    # 原生图表含当前正在形成的K线，盘中均线会随价格变化。
                    frame['MA5'] = ta.MA(frame, 5).ma
                    frame['MA20'] = ta.MA(frame, 20).ma
    finally:
        if api is not None:
            api.close()
