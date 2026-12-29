"""使用免费行情交易时段与公开交易日历区分休市、报价陈旧和同步等待。"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


def recovery(quote, calendar, connected):
    """休市无新行情时保留保护，不用过期报价解除冻结。"""
    state = session(quote, calendar, connected=connected)
    if state['code'] == 'closed':
        return dict(
            code='waiting_session',
            message='休市期间暂停交易',
            next_step='等待开市新报价，再核对账户、持仓和挂单',
        )
    if state['code'] == 'trading':
        return dict(
            code='waiting_account', message='等待重连后的账户与报价', next_step='核对通过前暂停策略委托'
        )
    return state


def seconds(value):
    hour, minute, second = map(int, value.split(':'))
    return hour * 3600 + minute * 60 + second


def session(quote, calendar, now=None, connected=True, sync_pending=False):
    now = now or datetime.now(ZoneInfo('Asia/Shanghai'))
    if not connected:
        return {
            'code': 'connection_lost',
            'message': '行情或交易连接中断',
            'next_step': '核对网络和账户，不重复发送未知委托',
        }
    if sync_pending:
        return {
            'code': 'sync_pending',
            'message': '成交与持仓正在核对',
            'next_step': '等待回报同步；超过30秒需核对账户',
        }
    if calendar is None:
        return {
            'code': 'calendar_unknown',
            'message': '交易日历待检查',
            'next_step': '日历未确认，不用本机计时器推断收盘或授权交易',
        }
    trading = {row.date.date(): bool(row.trading) for row in calendar.itertuples()}
    t = now.hour * 3600 + now.minute * 60 + now.second
    day = now.date()
    opened = False
    times = quote.get('trading_time') or {}
    for begin, end in times.get('day', []):
        if seconds(begin) <= t < seconds(end) and trading.get(day, False):
            opened = True
    for begin, end in times.get('night', []):
        start, finish = seconds(begin), seconds(end)
        if finish <= start:
            finish += 86400
        base = day
        point = t
        if t < start and t + 86400 < finish:
            base = day - timedelta(days=1)
            point += 86400
        gap = 3 if base.weekday() == 4 else 1
        # 节前停夜盘：不把跳过长假的下个交易日当作今晚必然开市。
        if (
            start <= point < finish
            and trading.get(base, False)
            and trading.get(base + timedelta(days=gap), False)
        ):
            opened = True
    if not opened:
        return {
            'code': 'closed',
            'message': '当前处于非交易时段',
            'next_step': '等待该合约下一交易时段；不把休市行情误判为认证失败',
        }
    try:
        stamp = datetime.fromisoformat(quote['datetime'])
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=ZoneInfo('Asia/Shanghai'))
        age = (now - stamp).total_seconds()
    except (ValueError, TypeError, KeyError):
        age = float('inf')
    if age > 10 or age < -2:
        return {
            'code': 'stale',
            'message': '交易时段内报价超过10秒未更新或时间超前',
            'next_step': '检查行情连接与合约活跃度；暂停新委托',
        }
    return {'code': 'trading', 'message': '交易时段内行情有效', 'next_step': '仍须通过账户、归属及风控检查'}
