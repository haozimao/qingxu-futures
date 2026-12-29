"""独立快期只读采集，隔离授权查询、交易状态和官方保证金试算。"""

import json
import time
from datetime import datetime

from tqsdk import tafunc
from tqsdk.scenario import TqScenario

from ... import capabilities, futures, market_state
from ..tianqin import plain, select


def watch(gateway, req):
    api = gateway.api
    symbol = req.symbol
    main = 'KQ.m@' + symbol.rstrip('0123456789')
    quote = api.get_quote(symbol)
    mapping = api.get_quote(main)
    features = {row['id']: row['permission'] for row in capabilities.describe(gateway.auth)['entries']}
    permission = features['trading_status']
    status = api.get_trading_status(symbol) if permission == 'available' else None
    calendar = futures.calendar_window(api.get_trading_calendar, datetime.now(futures.SH).year)
    rows = []
    previous = None
    until = time.monotonic() + req.seconds
    while True:
        raw = getattr(status, 'trade_status', '')
        code = {'CONTINOUS': 'trading', 'AUCTIONORDERING': 'auction', 'NOTRADING': 'closed'}.get(
            raw, 'unknown' if raw else 'empty'
        )
        q = select(quote, 'datetime last_price volume open_interest expire_datetime trading_time')
        connected = gateway.market_connected
        local = market_state.session(q, calendar, connected=connected)['code']
        actual = mapping.underlying_symbol
        key = (connected, actual, raw, local)
        if key != previous:
            rows.append(
                dict(
                    main=main,
                    underlying=actual,
                    raw=raw,
                    permission=permission,
                    status=code,
                    calendar=local,
                    connected=connected,
                    received=time.time(),
                    conflict=local in ('closed', 'trading')
                    and code in ('closed', 'trading', 'auction')
                    and local != code,
                    pending=sum(
                        o['volume_left']
                        for o in gateway.snapshot()['orders']
                        if o['status'] == 'ALIVE' and o['exchange_id'] + '.' + o['instrument_id'] == symbol
                    ),
                    **q,
                )
            )
            previous = key
        rows[-1]["last_seen"] = time.time()
        remaining = until - time.monotonic()
        if remaining <= 0:
            return rows
        gateway.tick(min(0.5, remaining))


def scenario(gateway, req):
    output = []
    with TqScenario(
        gateway.api, account=gateway.account, positions=gateway.api.get_position(), init_balance=req.capital
    ) as sim:

        def record(step):
            acc = sim.scenario_get_account()
            output.append(dict(step=step, **select(acc, 'margin risk_ratio')))

        sim.scenario_set_margin_rate(req.symbol, req.rate)
        record('unchanged')
        sim.scenario_insert_order(req.symbol, req.direction, req.offset, req.volume, req.price)
        record('adjusted')
        sim.scenario_set_margin_rate(req.symbol, req.raised)
        record('raised')
    return output


def fetch(gateway, req):
    api = gateway.api
    s = req.symbol
    match req.kind:
        case 'watch':
            return watch(gateway, req)
        case 'scenario':
            return scenario(gateway, req)
        case 'main':
            main = 'KQ.m@' + s.rstrip('0123456789')
            frame = api.query_his_cont_quotes(main, n=req.days).rename(columns={main: 'underlying'})
        case 'settlement':
            frame = api.query_symbol_settlement(s, days=req.days, start_dt=req.start)
        case 'ranking':
            frame = api.query_symbol_ranking(s, req.ranking, days=req.days, start_dt=req.start)
        case 'edb':
            frame = (
                api.query_edb_data(ids=[req.indicator], start_dt=req.start, end_dt=req.end)
                .rename_axis("date")
                .reset_index()
            )
        case 'bars':
            frame = api.get_kline_data_series(s, req.period, req.start, req.end).copy()
            for name in ("ma", "ema", "std", "hhv", "llv"):
                frame[name] = getattr(tafunc, name)(frame['close'], req.window)
        case 'ticks':
            frame = api.get_tick_data_series(s, req.start, req.end)
        case _:
            raise ValueError('不支持的数据类型')
    return plain(json.loads(frame.to_json(orient='records', date_format='iso', double_precision=15)))
