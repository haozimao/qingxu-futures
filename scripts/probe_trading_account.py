"""只读检查快期模拟合约和授权；不会下单、撤单、接管持仓或输出凭据。"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from datetime import date

from app import futures, market_state
from app.adapters.tianqin import Gateway, plain
from app.capabilities import describe


def main():
    gateway = Gateway('simulation')
    try:
        api = gateway.api
        main = api.get_quote('KQ.m@SHFE.ag')
        symbol = main.underlying_symbol
        if not symbol:
            raise RuntimeError('主连实际合约尚未确认')
        quote = api.get_quote(symbol)
        year = date.today().year
        calendar = futures.calendar_window(api.get_trading_calendar, year)
        state = market_state.session(
            {'datetime': quote.datetime, 'trading_time': plain(quote.trading_time)}, calendar
        )
        snap = gateway.snapshot()
        print(
            json.dumps(
                {
                    'mode': 'TqKq read only',
                    'symbol': symbol,
                    'expired': quote.expired,
                    'session': state,
                    'min_lots': gateway.order_limits(quote, 'OPEN')[0],
                    'positions': len(snap['positions']),
                    'alive_orders': sum(o['status'] == 'ALIVE' for o in snap['orders']),
                    'permissions': {x['id']: x['permission'] for x in describe(gateway.auth)['entries']},
                    'orders_sent': 0,
                },
                ensure_ascii=False,
            )
        )
    finally:
        gateway.close()


if __name__ == '__main__':
    main()
