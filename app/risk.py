"""统一开仓风控；允许正常减仓，不把风险阈值当作保证成交的止损线。"""

import math
import re
import time
from collections import deque
from datetime import datetime
from zoneinfo import ZoneInfo

from . import observability as obs
from .trading_types import AccountSnapshot

DEFAULTS = {
    'enabled': False,
    'pause_opening': False,
    'max_contract_lots': 1,
    'max_total_lots': 3,
    'max_margin_ratio': 0.4,
    'margin_estimate_rate': 0.2,
    'max_natural_day_loss': 0,
    'max_orders_per_minute': 20,
    'max_insert_per_second': 5,
    'max_cancel_per_second': 5,
    'max_operations_per_minute': 180,
    'reduce_reserve': 30,
}


EXTRA = (
    'max_trading_loss',
    'max_drawdown',
    'max_strategy_lots',
    'max_strategy_loss',
    'max_day_orders',
    'max_day_cancels',
    'max_day_volume',
    'max_active',
    'max_rejections',
    'max_deviation_ticks',
    'expiry_days',
    'delivery_months',
)
DEFAULTS.update(dict.fromkeys(EXTRA, 0), deadlines={})


class RiskRejected(RuntimeError):
    pass


def validate(config):
    result = {**DEFAULTS, **config}
    for key in EXTRA:
        if type(result[key]) is not int or not 0 <= result[key] <= 10**10:
            raise ValueError('附加风险限额必须为非负整数')
    for symbol, day in result['deadlines'].items():
        if not re.fullmatch(r'(SHFE|DCE|CZCE|INE|GFEX|CFFEX)\.[A-Za-z]{1,4}[0-9]{3,4}', symbol):
            raise ValueError('合约代码错误')
        if datetime.strptime(day, '%Y-%m-%d').date().isoformat() != day:
            raise ValueError('日期格式错误')
    for key in ('enabled', 'pause_opening'):
        if type(result[key]) is not bool:
            raise ValueError('风控开关必须为布尔值')
    for key in (
        'max_contract_lots',
        'max_total_lots',
        'max_orders_per_minute',
        'max_insert_per_second',
        'max_cancel_per_second',
        'max_operations_per_minute',
        'reduce_reserve',
    ):
        if type(result[key]) is not int or not 1 <= result[key] <= 10000:
            raise ValueError('风控手数或频率必须为有效正整数')
    for key in ('max_margin_ratio', 'margin_estimate_rate'):
        if type(result[key]) not in (float, int) or not 0 < result[key] <= 1:
            raise ValueError('保证金比例必须大于0且不超过1')
    if (
        type(result['max_natural_day_loss']) not in (float, int)
        or not math.isfinite(result['max_natural_day_loss'])
        or result['max_natural_day_loss'] < 0
    ):
        raise ValueError('自然日亏损上限必须为非负有限数值')
    if result['reduce_reserve'] >= result['max_operations_per_minute']:
        raise ValueError('减仓预留必须小于每分钟账户操作总量')
    return result


class RiskGate:
    def __init__(self, config, ledger):
        self.config = validate(config)
        self.ledger = ledger
        self.orders = deque()
        self.loss_halted = False

    def trading_limits(self, snapshot):
        c = self.config
        day = getattr(self.ledger, 'trading_day', None)
        if not day:
            return (
                'calendar_unknown'
                if any(
                    c[k]
                    for k in (
                        'max_trading_loss',
                        'max_drawdown',
                        'max_day_orders',
                        'max_day_cancels',
                        'max_day_volume',
                        'expiry_days',
                        'delivery_months',
                    )
                )
                or c['deadlines']
                else ''
            )
        a = snapshot['account']
        if (c['max_trading_loss'] or c['max_drawdown']) and (
            a.get('deposit') is None or a.get('withdraw') is None
        ):
            return 'cashflow_unknown'
        equity = a['balance'] - (a.get('deposit') or 0) + (a.get('withdraw') or 0)
        return self.ledger.observe_day(day, equity, c)

    def observe_account(self, snapshot: AccountSnapshot) -> None:
        """持续记录自然日首次账户权益，亏损熔断不必等到下一次开仓信号才告警。"""
        balance = snapshot.get('account', {}).get('balance')
        if (
            not self.config['enabled']
            or type(balance) not in (int, float)
            or not math.isfinite(balance)
            or balance <= 0
        ):
            return
        day = datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
        natural = self.ledger.day_state(day, balance, self.config['max_natural_day_loss'])
        halted = bool(self.trading_limits(snapshot)) or natural
        if halted and not self.loss_halted:
            obs.emit(
                'ERROR',
                'LOSS_LIMIT_LATCHED',
                '账户亏损保护或交易日数据检查未通过，暂停新增开仓',
                kind=self.ledger.kind,
            )
        self.loss_halted = halted

    def check(
        self,
        symbol: str,
        volume: int,
        offset: str,
        price: float,
        multiple: int,
        snapshot: AccountSnapshot,
        unconfirmed_margin: float = 0,
    ) -> None:
        c = self.config
        if offset != 'OPEN':
            return

        def reject(code):
            obs.emit(
                'ERROR',
                'RISK_REJECT',
                '新增开仓被风控拦截',
                kind=self.ledger.kind,
                symbol=symbol,
                reason_code=code,
            )
            raise RiskRejected('风控拦截：' + code + '；已暂停该策略，请到系统诊断查看原因')

        if snapshot.get('pending_sync'):
            reject('account_sync_pending')
        if c['pause_opening']:
            reject('opening_paused')
        if not c['enabled']:
            if self.ledger.kind == 'live':
                reject('live_risk_not_enabled')
            return
        account = snapshot['account']
        balance = account.get('balance')
        margin = account.get('margin')
        frozen = account.get('frozen_margin', 0)
        if (
            not all(
                type(v) in (int, float) and math.isfinite(v)
                for v in (balance, margin, frozen, price, multiple)
            )
            or balance <= 0
            or multiple <= 0
        ):
            reject('account_or_margin_data_invalid')
        reason = self.trading_limits(snapshot)
        if reason:
            reject(reason)
        day = getattr(self.ledger, 'trading_day', None)
        if symbol in c['deadlines'] and day and day >= c['deadlines'][symbol]:
            reject('delivery_cutoff')
        if c['max_day_orders'] or c['max_day_cancels']:
            flow = self.ledger.flow(day)
            cancels = sum(r['count'] for r in flow if r['operation'] == 'cancel')
            if c['max_day_cancels'] and cancels >= c['max_day_cancels']:
                reject('day_cancels')
            if c['max_day_orders'] and sum(r['count'] for r in flow) - cancels >= c['max_day_orders']:
                reject('day_orders')
        positions = snapshot.get('positions', [])
        total = sum((p.get('pos_long', 0) or 0) + (p.get('pos_short', 0) or 0) for p in positions)
        same = sum(
            (p.get('pos_long', 0) or 0) + (p.get('pos_short', 0) or 0)
            for p in positions
            if p.get('exchange_id', '') + '.' + p.get('instrument_id', '') == symbol
        )
        opening = [
            o for o in snapshot.get('orders', []) if o.get('offset') == 'OPEN' and o.get('status') == 'ALIVE'
        ]
        reserved = sum(o.get('volume_left', 0) for o in opening)
        same_reserved = sum(
            o.get('volume_left', 0)
            for o in opening
            if o.get('exchange_id', '') + '.' + o.get('instrument_id', '') == symbol
        )
        if c['max_active'] and sum(o['status'] == 'ALIVE' for o in snapshot['orders']) >= c['max_active']:
            reject('active_orders')
        if c['max_day_volume']:
            filled = max(snapshot.get('day_filled', 0), sum(t['volume'] for t in snapshot.get('trades', [])))
            pending = sum(o['volume_left'] for o in snapshot.get('orders', []) if o['status'] == 'ALIVE')
            if filled + pending + volume > c['max_day_volume']:
                reject('day_volume')
        if c['max_strategy_lots']:
            group = set(snapshot.get('strategy_symbols', [])) | {symbol}
            held = sum(
                p['pos_long'] + p['pos_short']
                for p in positions
                if p['exchange_id'] + '.' + p['instrument_id'] in group
            )
            waiting = sum(
                o['volume_left'] for o in opening if o['exchange_id'] + '.' + o['instrument_id'] in group
            )
            if held + waiting + volume > c['max_strategy_lots']:
                reject('strategy_lots')
        if same + same_reserved + volume > c['max_contract_lots']:
            reject('contract_lots_limit')
        if total + reserved + volume > c['max_total_lots']:
            reject('account_lots_limit')
        estimated = price * multiple * volume * c['margin_estimate_rate']
        # 同合约已有持仓时，实占每手保证金也作为保守估计下限。
        real = sum(
            p.get('margin') or 0
            for p in positions
            if p.get('exchange_id', '') + '.' + p.get('instrument_id', '') == symbol
        )
        if same:
            estimated = max(estimated, real * volume / same)
        available = account.get('available', balance - margin - frozen)
        if account.get('ctp_available') is not None and available is not None:
            available = min(available, account['ctp_available'])
        if available is None or not math.isfinite(available) or available < estimated + unconfirmed_margin:
            reject('available_funds')
        if (margin + frozen + estimated + unconfirmed_margin) / balance > c['max_margin_ratio']:
            reject('estimated_margin_limit')
        day = datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
        if self.ledger.day_state(day, balance, c['max_natural_day_loss']):
            reject('natural_day_loss_latched')
        now = time.monotonic()
        while self.orders and now - self.orders[0] > 60:
            self.orders.popleft()
        if (
            len(self.orders) >= c['max_orders_per_minute']
            or self.ledger.open_operations_since(time.time() - 60) >= c['max_orders_per_minute']
        ):
            reject('order_rate_limit')
        self.orders.append(now)
