"""期货开仓与交易日保护。原生 SDK 持有行情、账户和委托对象。"""

import math
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

SH = ZoneInfo('Asia/Shanghai')


def calendar_window(fetch, year):
    """覆盖两侧跨年夜盘。新年安排尚未发布时保留当年可用区间。"""
    start = date(year - 1, 12, 25)
    last = date(year, 12, 31)
    for start, end in ((start, date(year + 1, 1, 7)), (start, last), (date(year, 1, 1), last)):
        try:
            return fetch(start, end)
        except Exception as exc:
            if '交易日历可以处理的范围' not in str(exc):
                raise
    return None


def check_close(symbol, direction, offset, volume, pos, rows):
    """区分上期所、能源中心平今和平昨，并扣除尚未确认结束的同向平仓单。"""
    split = symbol.split('.')[0] in ('SHFE', 'INE')
    if not split and offset == 'CLOSETODAY':
        raise ValueError('该交易所使用 CLOSE 平仓')
    side = 'long' if direction == 'SELL' else 'short'
    field = side
    if split:
        field = ('' if side == 'long' else 'short_') + ('today' if offset == 'CLOSETODAY' else 'history')
    locked = sum(
        o['volume_left']
        for o in rows
        if o['status'] == 'ALIVE'
        and o['exchange_id'] + '.' + o['instrument_id'] == symbol
        and o['direction'] == direction
        and o['offset'] != 'OPEN'
        and (not split or o['offset'] == offset)
    )
    if volume + locked > min(pos[side], pos[field]):
        raise RuntimeError('平仓量超过可平持仓，请核对今昨仓和未完成平仓委托')


def trading_day(calendar, now=None):
    if calendar is None:
        return None
    now = now or datetime.now(SH)
    # 夜盘归属下一个交易日；周末、节假日及结算空档避免提前建立下一日基准。
    day = now.date()
    if 3 <= now.hour < 8 or 16 <= now.hour < 20:
        return None
    first = day + timedelta(days=int(now.hour >= 20))
    days = calendar.loc[calendar.trading & (calendar.date.dt.date >= first), 'date']
    if not len(days):
        return None
    target = days.iloc[0].date()
    if 8 <= now.hour < 16 and target != day:
        return None
    if now.hour >= 20 or now.hour < 3:
        base = day - timedelta(days=int(now.hour < 3))
        if target != base + timedelta(days=3 if base.weekday() == 4 else 1):
            return None
        if not (calendar.trading & (calendar.date.dt.date == base)).any():
            return None
    return target.isoformat()


def remaining(q, day):
    stamp = getattr(q, 'expire_datetime', None)
    if not stamp or not math.isfinite(stamp) or not day:
        return None
    return (datetime.fromtimestamp(stamp, SH).date() - datetime.fromisoformat(day).date()).days


def price_guard(q, price, direction, orders, symbol, market, offset=None):
    tick = getattr(q, 'price_tick', None)
    if tick and math.isfinite(tick) and abs(price / tick - round(price / tick)) > 1e-6:
        raise ValueError('委托价格不符合最小变动价位')
    for key, sign in [('upper_limit', 1), ('lower_limit', -1)]:
        bound = getattr(q, key, None)
        if bound and math.isfinite(bound) and sign * (price - bound) > 1e-8:
            raise ValueError('委托价格超出涨跌停范围')
    for row in orders:
        if (
            row['status'] != 'ALIVE'
            or row['exchange_id'] + '.' + row['instrument_id'] != symbol
            or row.get('direction') == direction
        ):
            continue
        other = row.get('limit_price')
        if (
            market
            or row.get('market')
            or not other
            or (price >= other if direction == 'BUY' else price <= other)
        ):
            raise RuntimeError('对向活动委托可能自成交，请等待撤单确认')
        if offset == 'OPEN' and row.get('offset') == 'OPEN':
            raise RuntimeError('存在反向开仓挂单，请等待撤余与持仓确认')


def task_guard(runtime, q, price, rules):
    if not rules['enabled']:
        return
    if rules['delivery_months']:
        day = getattr(runtime.gateway.ledger, 'trading_day', None)
        year, month = getattr(q, 'delivery_year', 0), getattr(q, 'delivery_month', 0)
        if (
            not day
            or not isinstance(year, int)
            or year < 1
            or not isinstance(month, int)
            or not 1 <= month <= 12
        ):
            raise RuntimeError('交易日或交割月份未知，禁止开仓')
        current = date.fromisoformat(day)
        if (year - current.year) * 12 + month - current.month < rules['delivery_months']:
            raise RuntimeError('已进入交割月份禁开期')
    if rules['expiry_days']:
        left = remaining(q, getattr(runtime.gateway.ledger, 'trading_day', None))
        if left is None or left <= rules['expiry_days']:
            raise RuntimeError('到期日未知或已进入临近交割禁开期')
    if rules['max_deviation_ticks']:
        if (
            not math.isfinite(q.last_price)
            or not math.isfinite(q.price_tick)
            or q.price_tick <= 0
            or abs(price - q.last_price) > rules['max_deviation_ticks'] * q.price_tick
        ):
            raise RuntimeError('开仓价格偏离最新价过大')
    if rules['max_rejections'] and runtime.rejects >= rules['max_rejections']:
        raise RuntimeError('连续拒单达到上限，请核对柜台回报')
    if rules['max_strategy_loss']:
        if not math.isfinite(q.last_price):
            raise RuntimeError('策略估值不可用')
        observe_loss(runtime, q, rules['max_strategy_loss'])
        if runtime.loss_locked:
            raise RuntimeError('本次策略亏损达到上限')
        if runtime.pending_fees:
            raise RuntimeError('风控拦截：本任务成交手续费未核实，无法确认亏损额度，禁止新增开仓')


def observe_loss(runtime, q, limit):
    if limit and math.isfinite(q.last_price):
        pnl = (q.last_price * runtime.fill_net - runtime.fill_cost) * q.volume_multiple - runtime.fill_fees
        if pnl <= -limit:
            runtime.loss_locked = True
