"""委托校验、预占、报撤单和撤单重试。"""

import inspect
import math
import time
from datetime import datetime
from numbers import Integral, Real
from zoneinfo import ZoneInfo

from tqsdk import TqApi

from ... import futures, resume, runtime_health, store
from ... import observability as obs
from ...risk import validate as validate_risk
from .capabilities import check_order


def quote_age(quote):
    try:
        moment = datetime.fromisoformat(quote['datetime'])
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=ZoneInfo('Asia/Shanghai'))
        age = time.time() - moment.timestamp()
        return float("inf") if age < -2 else max(0, age)
    except (ValueError, TypeError, KeyError):
        return float('inf')


class OrderMixin:
    def check_intervention(self, snap, pos):
        """在采集与 SDK 内部追单前检查同合约外部操作，异常后不可自行恢复。"""
        foreign = any(
            o['status'] == 'ALIVE'
            and (o.get('exchange_id'), o.get('instrument_id')) == tuple(self.symbol.split('.', 1))
            and not o['order_id'].startswith(self.prefix)
            for o in snap['orders']
        )
        changed = self.kind != 'backtest' and (
            any(
                not row[0].startswith(self.prefix)
                for row in resume.fills(self.symbol, snap) - self.initial_fills
            )
            or any(
                o['order_id'] in self.issued
                and o['status'] == 'FINISHED'
                and o.get('volume_left')
                and o.get('exchange_order_id')
                and not o.get('is_error')
                and not self.issued[o['order_id']].get('advanced')
                and o['order_id'] not in self.cancel_sent
                for o in snap['orders']
            )
        )
        if foreign or changed or (pos['long'] and pos['short']):
            self.conflict = True
            self.flatten = False
            self.last_result.update(checkpoint=None, conflict=True, position=pos)
            if self.gateway.ledger:
                runtime_health.latch(self.key, 'external_intervention')
                with self.gateway.ledger.order_lock():
                    self.gateway.ledger.sync(self.id, self.symbol, True)
            raise RuntimeError('检测到外部委托、成交、非预期撤单或双向持仓，停止策略，请核对账户')

    def projected_net(self, snap):
        """SDK 分拆或反手可早于外层采集。只计入尚未采集的本任务成交。"""
        delta = {}
        for t in snap['trades']:
            if t['order_id'] in self.issued and t.get('price') is not None and math.isfinite(t['price']):
                key = t['order_id'] + '/' + t['trade_id'] + '/' + str(t.get('trade_date_time', 0))
                if key not in self.trades:
                    delta[key] = t['volume'] if t['direction'] == 'BUY' else -t['volume']
        return self.fill_net + sum(delta.values())

    def pending_claims(self) -> list[dict]:
        result = []
        for order in self.rows():
            if (
                order['order_id'] not in self.issued
                or order['status'] != 'ALIVE'
                or order['volume_left'] <= 0
            ):
                continue
            price = order.get('limit_price') or self.issued[order['order_id']]['limit_price']
            result.append(
                {
                    key: value
                    for key, value in {**order, 'limit_price': price}.items()
                    if key
                    in (
                        'order_id',
                        'exchange_id',
                        'instrument_id',
                        'offset',
                        'direction',
                        'volume_left',
                        'volume_orign',
                        'limit_price',
                        'status',
                        'exchange_order_id',
                    )
                }
            )
        return result

    def insert(self, api: TqApi, args: tuple, kwargs: dict, from_sdk: bool = False):
        """原生订单仍经过统一账户、合约、报价、手数及自有风控检查。"""
        if not self.ready:
            raise RuntimeError('账户尚未完成初始化')
        if self.stopping and (not self.flatten or not self.cleaning or not from_sdk):
            raise RuntimeError('策略正在停止，禁止新增委托')
        if self.helpers and not from_sdk:
            raise RuntimeError('同一任务不能混用TargetPosTask与手工insert_order')
        if not from_sdk:
            self.manual_used = True
        self.controls()
        signature = inspect.signature(TqApi.insert_order)
        bound = signature.bind(api, *args, **kwargs)
        bound.apply_defaults()
        values = dict(bound.arguments)
        values.pop(next(iter(signature.parameters)))
        symbol, volume, offset = values['symbol'], values['volume'], values['offset']
        if symbol != self.symbol:
            raise RuntimeError('脚本交易合约与本次明确选择不一致')
        g, q = self.gateway, self.gateway.quotes[symbol]
        if values['direction'] not in ('BUY', 'SELL') or offset not in ('OPEN', 'CLOSE', 'CLOSETODAY'):
            raise ValueError('期货委托方向或开平标志无效')
        if self.stopping and offset == 'OPEN':
            raise RuntimeError('停止期间禁止开仓')
        # SDK 调仓协程可先于外层 wait_update 返回，在发单边界先处理已到达的连接通知。
        if g.ledger:
            g.update_connections()
            if getattr(g, 'recheck_at', None) is not None:
                with g.ledger.order_lock():
                    g.ledger.sync(self.id, self.symbol, True)
                self.last_save = 0
                raise RuntimeError('连接变化后尚未核对账户和报价，暂停委托')
        position = g.position(symbol)
        expected = self.fill_net
        if g.ledger:
            observed = g.snapshot()
            self.check_intervention(observed, position)
            expected = self.projected_net(observed)
            if (
                self.conflict
                or runtime_health.halt_path(self.key).exists()
                or runtime_health.halt_path('live_broker' if self.kind == 'live' else 'broker').exists()
            ):
                raise RuntimeError('检测到运行熔断，禁止追加委托')
        if self.config.get('exit_order'):
            initial = self.config['exit_order']['net']
            if not (
                self.cleaning
                and self.flatten
                and offset != 'OPEN'
                and 0 <= time.time() - int(self.config['exit_order']['stamp']) < 90
                and position['net'] == self.fill_net
                and initial * position['net'] > 0
                and abs(position['net']) <= abs(initial)
                and values['direction'] == ('SELL' if initial > 0 else 'BUY')
            ):
                raise RuntimeError('独立平仓期间持仓或方向发生变化，禁止追加委托')
        if offset == 'OPEN' and (
            values['direction'] == 'BUY'
            and position['short']
            or values['direction'] == 'SELL'
            and position['long']
        ):
            raise RuntimeError('检测到反向持仓，必须先平仓确认再反手')
        if self.kind != 'backtest' and (
            not g.trade_connected or not g.market_connected or quote_age(g.quote(symbol)) > 10
        ):
            raise RuntimeError('检测到行情或交易连接异常、报价过期，暂停委托')
        if self.uncertain_since is not None or (g.ledger and position['net'] != expected):
            raise RuntimeError('检测到成交与持仓尚未核对一致，禁止追加委托')
        if values['limit_price'] is None:
            price = q.ask_price1 if values['direction'] == 'BUY' else q.bid_price1
        elif isinstance(values['limit_price'], Real) and not isinstance(values['limit_price'], bool):
            price = values['limit_price'] = float(values['limit_price'])
        else:
            raise ValueError('当前商品期货任务使用数值限价或SDK支持的市价，不使用中金所专用报价指令')
        if isinstance(volume, Integral) and not isinstance(volume, bool):
            volume = values['volume'] = int(volume)
        if type(volume) is not int or volume < 1:
            raise ValueError('委托手数必须为正整数')
        if not math.isfinite(price) or price <= 0:
            raise RuntimeError('检测到委托报价无效')
        market = values['limit_price'] is None
        advanced = check_order(values)
        minimum, maximum = g.order_limits(q, offset, market)
        if volume < minimum or volume > maximum:
            raise RuntimeError('委托手数超出该合约单笔最小或最大限制，请在原生策略中分批处理')
        if offset != 'OPEN':
            futures.check_close(symbol, values['direction'], offset, volume, position, self.rows())
        original = values.get('order_id')
        oid = self.order_ids.allocate(original, self.issued)
        values['order_id'] = oid
        futures.price_guard(q, price, values['direction'], self.rows(), symbol, market, offset)
        exchange, instrument = symbol.split('.', 1)
        intent = {
            'advanced': advanced,
            'market': market,
            'order_id': oid,
            'exchange_id': exchange,
            'instrument_id': instrument,
            'status': 'ALIVE',
            'exchange_order_id': '',
            'last_msg': '',
            'volume_orign': volume,
            'volume_left': volume,
            'direction': values['direction'],
            'offset': offset,
            'limit_price': price,
            'insert_date_time': int(time.time() * 1e9),
        }
        if g.ledger:
            with g.ledger.order_lock():
                g.risk.config = validate_risk(store.meta('risk_' + self.kind, {}))
                snap, reserve = g.ledger.risk_snapshot(g.snapshot(), g.risk.config['margin_estimate_rate'])
                g.ledger.trading_day = futures.trading_day(self.calendar)
                if g.risk.config['max_day_volume'] and offset == 'OPEN':
                    snap['day_filled'] = g.ledger.shared_volume(snap.get('trades', []))
                intent_data = dict(
                    advanced=advanced,
                    market=market,
                    direction=values['direction'],
                    offset=offset,
                    volume=volume,
                    price=price,
                    source="flatten" if self.cleaning else "sdk" if from_sdk else "manual",
                    signal=self.signal_context if from_sdk and not self.cleaning else None,
                    revision=self.config['snapshot']['spec'].get('revision'),
                    bound_source=self.config.get('binding', {}).get('bound_source'),
                    risk_enabled=g.risk.config['enabled'],
                    limit=g.risk.config['max_total_lots'],
                )
                stage = "strategy"
                try:
                    if offset == 'OPEN':
                        # SDK 可能先于外层采集提交下一笔，必须看到本批费用补报和修订。
                        if g.risk.config['enabled'] and g.risk.config['max_strategy_loss']:
                            self.update_fills(observed['trades'])
                            if self.unpriced or self.fill_net != position['net']:
                                raise RuntimeError('风控拦截：成交估值或持仓未核对，禁止开仓')
                        futures.task_guard(self, q, price, g.risk.config)
                        futures.price_guard(
                            q, price, values['direction'], snap['orders'], symbol, market, offset
                        )
                    stage = "account"
                    g.risk.check(symbol, volume, offset, price, q.volume_multiple, snap, reserve)
                    stage = "rate"
                    if not g.ledger.reserve_operation(
                        'open' if offset == 'OPEN' else 'close',
                        exchange,
                        g.risk.config,
                        self.id,
                        oid,
                        self.cleaning,
                    ):
                        raise RuntimeError(
                            '风控拦截：账户报单频率达到预算；停止并保留待核对状态，必要减仓另有预留预算'
                        )
                except (ValueError, RuntimeError):
                    g.ledger.append(
                        'RISK_BLOCK',
                        dict(intent_data, stage=stage),
                        task_id=self.id,
                        order_id=oid,
                        symbol=symbol,
                    )
                    raise
                g.ledger.append(
                    'ORDER_INTENT',
                    intent_data,
                    task_id=self.id,
                    order_id=oid,
                    symbol=symbol,
                    event_key=oid,
                )
                self.issued[oid] = intent
                pos = g.position(symbol)
                g.ledger.claim(
                    self.id,
                    symbol,
                    pos['long'] + pos['short'],
                    self.pending_claims(),
                    price,
                    q.volume_multiple,
                    position=pos,
                    trades=snap['trades'],
                    reason='reserve',
                )
        else:
            self.issued[oid] = intent
        self.order_context[oid] = dict(
            advanced=advanced,
            market=market,
            source='flatten' if self.cleaning else 'sdk' if from_sdk else 'manual',
            signal=self.signal_context if from_sdk and not self.cleaning else None,
            before=position,
            quote=g.quote(symbol).get('datetime'),
        )
        if original:
            self.order_ids.aliases[original] = oid
        try:
            order = TqApi.insert_order(api, **values)
        except Exception:
            if g.ledger:
                with g.ledger.order_lock():
                    g.ledger.sync(self.id, self.symbol, True)
                g.ledger.append(
                    "SUBMIT_UNKNOWN", {"confirmed": False}, task_id=self.id, order_id=oid, symbol=symbol
                )
            raise
        if g.ledger:
            g.ledger.append("SDK_RETURN", {"returned": True}, task_id=self.id, order_id=oid, symbol=symbol)
        return order

    def cancel(self, api, order, account=None):
        oid = order if isinstance(order, str) else order.order_id
        oid = self.order_ids.resolve(oid)
        if not oid.startswith(self.prefix):
            raise RuntimeError('禁止撤销不属于本任务的委托')
        if oid not in self.cancel_sent:
            self.cancel_queue[oid] = account

    def flush_cancels(self, api: TqApi) -> None:
        """同一撤单只提交一次；账户预算未到时保留请求，继续推进SDK后再试。"""
        for oid, account in list(self.cancel_queue.items()):
            g = self.gateway
            if g.ledger:
                try:
                    with g.ledger.order_lock():
                        config = validate_risk(store.meta('risk_' + self.kind, {}))
                        g.ledger.trading_day = futures.trading_day(self.calendar)
                        if not g.ledger.reserve_operation(
                            'cancel', self.symbol.split('.')[0], config, self.id, oid, self.cleaning
                        ):
                            continue
                        g.ledger.append('CANCEL_REQUEST', {}, task_id=self.id, order_id=oid)
                except Exception:
                    obs.emit(
                        'CRITICAL',
                        'CANCEL_AUDIT_FAILED',
                        '撤单审计或预算存储失败，仍尝试本任务必要撤单',
                        task_id=self.id,
                    )
            TqApi.cancel_order(api, oid, account=account)
            self.cancel_sent.add(oid)
            self.cancel_queue.pop(oid, None)
