"""独立进程运行原生天勤脚本；只在SDK边界接入账户选择、审计和停止保护。"""

import contextlib
import hashlib
import inspect
import json
import math
import sys
import time
import types
from collections import deque
from datetime import date, datetime
from numbers import Integral
from unittest.mock import patch
from zoneinfo import ZoneInfo

import tqsdk
from tqsdk import BacktestFinished, TqApi
from tqsdk.algorithm import Twap as Twap
from tqsdk.lib import TargetPosScheduler as TargetPosScheduler
from tqsdk.lib import TargetPosTask as TargetPosTask

from .. import faults, futures, market_state, registry, resume, runtime_health, store
from .. import observability as obs
from ..paths import RUNS
from ..report_writer import ReportWriter
from ..risk import validate as validate_risk
from ..subscriptions import SubscriptionBudget, validate_period
from .tqsdk.compatibility import HostedMixin
from .tqsdk.execution_policy import target_gap, target_options
from .tqsdk.lifecycle import LifecycleMixin, ScriptStopped
from .tqsdk.order_mapping import OrderIds
from .tqsdk.orders import OrderMixin, quote_age
from .tqsdk.session import SessionMixin


class Output:
    """策略print按行收集；实际凭据不进入网页、结构化日志或结果。"""

    def __init__(self, runtime):
        self.runtime, self.buffer = runtime, ''

    def write(self, value):
        self.buffer = (self.buffer + str(value))[-16000:]
        while '\n' in self.buffer:
            line, self.buffer = self.buffer.split('\n', 1)
            self.runtime.output(line)
        return len(value)

    def flush(self):
        if self.buffer:
            self.runtime.output(self.buffer)
            self.buffer = ''


class Runtime(SessionMixin, LifecycleMixin, HostedMixin, OrderMixin):
    """一个任务一个账户会话；策略源码始终是普通Python，不实现平台回调。"""

    def __init__(self, task: dict):
        self.task, self.config = task, task['config']
        self.id, self.kind = task['id'], task['kind']
        self.symbol, self.prefix = self.config['symbol'], 'QT_' + self.id + '_'
        self.key = 'native-' + self.id
        self.progress = runtime_health.Progress(self.key)
        self.writer = ReportWriter()
        self.api = self.gateway = self.account = None
        self.ready = self.closed = self.stopping = self.cleaning = False
        self.flatten = self.finished = self.conflict = False
        self.helpers, self.issued, self.frames = [], {}, {}
        self.order_ids = OrderIds(self.prefix)
        self.script_scope = {}
        self.restore_pending = None
        self.target_parameters = {}
        self.signal_context = None
        self.requests = []
        self.target_changes = self.failed_targets = 0
        self.order_context = {}
        self.unconfirmed_fills = set()
        self.quote_hash = hashlib.sha256()
        self.last_point = None
        self.quote_points = 0
        self.recoveries = deque(maxlen=20)
        self.recheck_before = None
        self.waiting_connection = False
        self.first_quote = None
        self.trades, self.signals = {}, deque(maxlen=20000)
        self.candles, self.equity, self.messages = deque(maxlen=20000), deque(maxlen=30000), deque(maxlen=200)
        self.secrets, self.target, self.manual_used = [], 0, False
        self.started = time.time()
        self.last_control = self.last_save = self.last_sample = 0
        self.quote_updates, self.last_quote, self.uncertain_since = 0, '', None
        self.cleanup_error, self.signal_count = '', 0
        self.last_result = {}
        self.subscriptions = SubscriptionBudget()
        self.cancel_queue = {}
        self.cancel_sent = set()
        self.initial_fills = set()
        self.calendar = None
        self.calendar_year = None
        self.failure = None
        self.rejects = 0
        self.loss_locked = False
        self.controller = None
        self.reported = {}
        self.fill_totals = {}
        self.unpriced = set()
        self.fee_rows = {}
        self.pending_fees = set()
        self.fill_net = self.fill_cost = self.fill_fees = 0

    def target_options(self, args: tuple, kwargs: dict) -> tuple[tuple, dict]:
        return target_options(
            args,
            kwargs,
            self.symbol,
            self.gateway.quotes[self.symbol],
            self.config.get("split_mode", "official"),
        )

    def output(self, line):
        text = str(line)
        for value in self.secrets:
            if value:
                text = text.replace(value, '[已隐藏]')
        if text.strip():
            self.messages.append({'time': time.time(), 'message': text[:1000]})

    def rows(self):
        """包含尚未确认的本地意图，避免资金和手数预留漏算。"""
        rows = {o['order_id']: o for o in self.gateway.snapshot()['orders']}
        for oid, intent in self.issued.items():
            if oid not in rows:
                rows[oid] = dict(intent)
            row = rows[oid] = {
                **rows[oid],
                'advanced': intent.get('advanced'),
                'market': intent.get('market'),
            }
            if not row.get('volume_orign') and not row.get('exchange_order_id'):
                rows[oid] = dict(intent)
                continue
            if (
                not row.get('exchange_order_id')
                and not row.get('last_msg')
                and row.get('status') == 'FINISHED'
                and row.get('volume_left')
            ):
                rows[oid] = {**intent, **row, 'status': 'ALIVE'}
        return list(rows.values())

    def update_fills(self, trades):
        """采集与开仓前共用逐笔归集，旧任务的手续费修订不重复计入仓位。"""
        fees_changed = False
        for trade in trades:
            key = trade['order_id'] + '/' + trade['trade_id'] + '/' + str(trade.get('trade_date_time', 0))
            own = trade['order_id'].startswith(self.prefix)
            if not own and key not in self.fee_rows:
                continue
            fee = trade.get('commission')
            if type(fee) not in (float, int) or not math.isfinite(fee) or fee < 0:
                fee = None
            if key not in self.fee_rows or self.fee_rows[key] != fee:
                self.fee_rows[key] = fee
                fees_changed = True
                if fee is None:
                    self.pending_fees.add(key)
                else:
                    self.pending_fees.discard(key)
            if not own:
                continue
            if trade.get('price') is None or not math.isfinite(trade['price']):
                self.unpriced.add(key)
                continue
            self.unpriced.discard(key)
            old = self.trades.get(key)
            if old is None or old.get('commission') != fee or any(old.get(k) != v for k, v in trade.items()):
                for row, sign in ((old, -1), (trade, 1)):
                    if row is None:
                        continue
                    oid = row['order_id']
                    quantity = sign * row['volume']
                    self.fill_totals[oid] = self.fill_totals.get(oid, 0) + quantity
                    signed = quantity if row['direction'] == 'BUY' else -quantity
                    self.fill_net += signed
                    self.fill_cost += signed * row['price']
                self.trades[key] = dict(trade, commission=fee)
                self.unconfirmed_fills.add(key)
        if fees_changed:
            self.fill_fees = math.fsum(v for v in self.fee_rows.values() if v is not None)

    def collect(self) -> None:
        """复制展示数据及逐笔审计；原生SDK负责下单、跟单及成交推进。"""
        if not self.ready:
            return
        g = self.gateway
        g.update_connections()
        snap = g.snapshot()
        q, pos = g.quote(self.symbol), g.position(self.symbol)
        if self.kind == "backtest":
            point = tuple(q.get(k) for k in ("datetime", "last_price", "bid_price1", "ask_price1"))
            if point != self.last_point:
                self.quote_hash.update(json.dumps(point, allow_nan=False).encode() + b"\n")
                self.quote_points += 1
                self.last_point = point
        self.first_quote = self.first_quote or q['datetime']
        if q['datetime'] != self.last_quote:
            self.quote_updates += 1
            self.last_quote = q['datetime']
        self.update_fills(snap['trades'])
        changed = False
        for order in snap['orders']:
            if order['order_id'] in self.issued and order['volume_orign']:
                oid = order['order_id']
                if order['status'] == 'FINISHED':
                    rejected = bool(order.get('is_error') or self.reported.get(oid))
                    if self.reported.get(oid) != rejected:
                        self.reported[oid] = rejected
                        changed = True
                saved_price = self.issued[order['order_id']]['limit_price']
                self.issued[order['order_id']].update(order)
                if self.issued[order['order_id']]['limit_price'] is None:
                    self.issued[order['order_id']]['limit_price'] = saved_price
        if changed:
            # 按本任务提交顺序重算终态。迟到错误可修正，重复回报不累加。
            self.rejects = 0
            for oid in self.issued:
                if oid in self.reported:
                    self.rejects = self.rejects + 1 if self.reported[oid] else 0
        if len(self.trades) > 20000:
            raise RuntimeError('单任务成交记录达到容量保护阈值，完整审计保留')
        expected = self.fill_net
        self.check_intervention(snap, pos)
        # 委托、成交和持仓分批到达时保留核对窗口，不将终态直接视为已成交。
        mismatch = bool(self.unpriced) or pos['net'] != expected
        # 重连通知可能与断线同批抵达。新报价和有效资金、仓单共同确认前保留原预占。
        if g.ledger and getattr(g, 'recheck_at', None) is not None:
            if self.recheck_before is None:
                self.recheck_before = dict(
                    detected=g.recheck_at,
                    expected_net=expected,
                    order_ids=list(self.issued)[-100:],
                    net=pos['net'],
                )
        observed = {order['order_id']: order for order in snap['orders']}
        mismatch |= any(
            intent['status'] == 'ALIVE' and (oid not in observed or not observed[oid].get('volume_orign'))
            for oid, intent in self.issued.items()
        )
        totals = self.fill_totals
        for order in snap['orders']:
            if not order['order_id'].startswith(self.prefix):
                continue
            fills = totals.get(order['order_id'], 0)
            mismatch |= order['volume_orign'] - order['volume_left'] != fills
        # 连接或新报价未恢复时冻结信号，保持占用。恢复后才计算回报差异窗口。
        waiting = bool(
            g.ledger
            and getattr(g, 'recheck_at', None) is not None
            and not (
                g.trade_connected
                and g.market_connected
                and quote_age(q) <= min(10, time.time() - g.recheck_at)
                and snap['account'].get('balance') is not None
                and math.isfinite(snap['account']['balance'])
            )
        )
        if self.waiting_connection != waiting:
            if self.waiting_connection:
                self.uncertain_since = None
            self.last_save = 0
        self.waiting_connection = waiting
        mismatch |= waiting
        if mismatch and self.uncertain_since is None and g.ledger:
            with g.ledger.order_lock():
                g.ledger.sync(self.id, self.symbol, True)
        if mismatch:
            if self.uncertain_since is None:
                self.uncertain_since = time.monotonic()
            elif not waiting and time.monotonic() - self.uncertain_since > 30:
                self.conflict = True
                raise RuntimeError('委托、成交与持仓30秒内未核对一致，请核对账户')
        else:
            if self.uncertain_since is not None:
                self.last_save = 0
            self.uncertain_since = None
            for key in self.unconfirmed_fills:
                self.trades[key]['reconciled_net'] = pos['net']
            self.unconfirmed_fills.clear()
        if self.kind != 'backtest':
            self.refresh_calendar()
        main = self.main_frame()
        if main is not None and len(main) > 1:
            row = main.iloc[-2]
            if row.datetime > 0 and all(math.isfinite(row[k]) for k in ('open', 'high', 'low', 'close')):
                candle = {
                    k: int(row[k]) if k == 'datetime' else float(row[k])
                    for k in ('datetime', 'open', 'high', 'low', 'close')
                }
                candle.update(
                    {
                        key: float(row[key]) if math.isfinite(row[key]) else None
                        for key in ('volume', 'open_oi', 'close_oi')
                        if key in row
                    }
                )
                if not self.candles or self.candles[-1]['datetime'] != candle['datetime']:
                    self.candles.append(candle)
        if q['datetime'] and (self.kind == 'backtest' or time.time() - self.last_sample >= 5):
            if not self.equity or self.equity[-1]['time'] != q['datetime']:
                self.equity.append(
                    {'time': q['datetime'], 'balance': snap['account']['balance'], 'position': pos['net']}
                )
            self.last_sample = time.time()
        save = time.time() - self.last_save >= 1
        if g.ledger:
            if save:
                g.risk.config = validate_risk(store.meta('risk_' + self.kind, {}))
            if not mismatch and g.risk.config['enabled']:
                futures.observe_loss(self, g.quotes[self.symbol], g.risk.config['max_strategy_loss'])
        if save:
            if g.ledger:
                g.ledger.capture(snap)
                g.ledger.trading_day = futures.trading_day(self.calendar)
                g.risk.observe_account(snap)
                with g.ledger.order_lock():
                    if not mismatch:
                        if g.risk.config['max_day_volume']:
                            g.ledger.shared_volume(snap['trades'])
                        g.ledger.claim(
                            self.id,
                            self.symbol,
                            max(pos['long'] + pos['short'], abs(expected)),
                            self.pending_claims(),
                            q['last_price'] or 0,
                            self.gateway.quotes[self.symbol].volume_multiple,
                            position=pos,
                            trades=snap['trades'],
                            reason="reconciled",
                        )
                        g.ledger.sync(self.id, self.symbol, False)
                        if self.recheck_before is not None:
                            self.recoveries.append(
                                dict(
                                    before=self.recheck_before,
                                    quote=q['datetime'],
                                    confirmed=time.time(),
                                    net=pos['net'],
                                    order_ids=[oid for oid in observed if oid in self.issued][-100:],
                                )
                            )
                            self.recheck_before = None
                        g.recheck_at = None
            result = self.result()
            self.writer.submit('task:' + self.id, result)
            self.last_result, self.last_save = result, time.time()

    def main_frame(self):
        return (
            self.frames.get((self.symbol, self.config['bar_seconds']))
            if (self.symbol, self.config['bar_seconds']) in self.frames
            else next((frame for (symbol, _), frame in self.frames.items() if symbol == self.symbol), None)
        )

    def refresh_calendar(self):
        year = datetime.now(ZoneInfo('Asia/Shanghai')).year
        if self.calendar_year == year:
            return
        if self.kind == 'backtest':
            year = date.fromisoformat(self.config['start']).year
        if self.calendar_year == year:
            return
        self.calendar = futures.calendar_window(
            lambda start, end: TqApi.get_trading_calendar(self.api, start, end), year
        )
        self.calendar_year = year

    def check_subscription(self, symbols: str | list[str] | tuple[str, ...]) -> None:
        binding = self.config.get('binding')
        if not binding or not self.ready or binding['dynamic']:
            return
        requested = {symbols} if isinstance(symbols, str) else set(symbols)
        if requested - set(binding['quotes']) - {self.symbol}:
            raise RuntimeError("行情合约超出预览范围，请在主文件明确辅助合约后重新核对")

    def subscribe(self, api, kind, symbol, period=0, *args, **kwargs):
        self.check_subscription(symbol)
        if kind == 'bars':
            validate_period(period)
        method = TqApi.get_kline_serial if kind == 'bars' else TqApi.get_tick_serial
        values = (symbol, period, *args) if kind == 'bars' else (symbol, *args)
        bound = inspect.signature(method).bind(api, *values, **kwargs)
        bound.apply_defaults()
        length = bound.arguments.get('data_length', 200)
        key, existed = self.subscriptions.reserve(
            kind, symbol, period, length, bound.arguments.get('adj_type')
        )
        try:
            frame = method(api, *values, **kwargs)
        except BaseException:
            if not existed:
                self.subscriptions.serials.pop(key, None)
            raise
        if not existed:
            times = frame.get('datetime')
            valid = times[times > 0] if times is not None else []
            self.requests.append(
                dict(
                    kind=kind,
                    symbols=list(key[1]),
                    seconds=period,
                    requested=length,
                    initial_valid=len(valid),
                    first_ns=int(valid.iloc[0]) if len(valid) else None,
                    quote_at_return=self.gateway.quote(self.symbol).get('datetime'),
                )
            )
        if kind == 'bars' and isinstance(symbol, str):
            self.frames[(symbol, period)] = frame
        return frame

    def signal(self, symbol: str, target: int, apply=lambda volume: None, scope=None):
        if self.conflict:
            raise RuntimeError('持仓归属冲突，禁止继续调仓')
        if symbol != self.symbol:
            raise RuntimeError('脚本交易合约与本次选择不一致')
        if isinstance(target, Integral) and not isinstance(target, bool):
            target = int(target)
        if type(target) is not int:
            raise ValueError('目标手数必须为整数')
        frame = self.main_frame()
        item = dict(
            time=None,
            close=None,
            target=target,
            call=self.signal_count + 1,
            inputs=registry.research.inputs(self.config.get('binding', {}).get('template'), scope or {}),
            reason='原生TargetPosTask.set_target_volume',
            status='failed',
            changed=False,
            confirmed_at_quote=self.gateway.quote(self.symbol).get('datetime'),
            confirmation='调用时可见的参考柱，不代表真实触发条件',
        )
        if frame is not None and len(frame) > 1:
            row = frame.iloc[-2]
            if row.datetime > 0 and math.isfinite(row.close):
                item.update(time=int(row.datetime), close=float(row.close))
        try:
            result = apply(target)
        except Exception as exc:
            item['error'] = type(exc).__name__
            self.failed_targets += 1
            raise
        else:
            item.update(status='accepted', changed=self.signal_context is None or self.target != target)
            self.target_changes += int(item['changed'])
            self.target = target
            self.signal_context = dict(target=target, call=item['call'], bar_time=item['time'])
            return result
        finally:
            self.signal_count += 1
            if self.gateway.ledger:
                key = self.gateway.ledger.append('SIGNAL', item, task_id=self.id, symbol=symbol)
                if item['status'] == 'accepted':
                    self.signal_context['signal_id'] = key
            self.signals.append(item)

    def result(self) -> dict:
        if not self.ready:
            return dict(self.last_result)
        g = self.gateway
        kinds = {x['kind'] for x in self.requests if self.symbol in x['symbols']}
        source = 'ticks' if 'ticks' in kinds else 'bars' if 'bars' in kinds else 'implicit'
        position = g.position(self.symbol)
        costs = [trade.get('commission') for trade in self.trades.values()]
        unknown = sum(value is None for value in costs)
        return {
            'symbol': self.symbol,
            'account_type': {'live': 'TqAccount', 'simulation': 'TqKq', 'backtest': 'TqSim (backtest only)'}[
                self.kind
            ],
            'fault': self.failure,
            'cleanup_error': self.cleanup_error,
            'checkpoint': resume.checkpoint(self, position),
            'strategy_loss_locked': self.loss_locked,
            'strategy_pending_fees': len(self.pending_fees),
            'conflict': self.conflict,
            'rejects': self.rejects,
            'expiry_days': futures.remaining(g.quotes[self.symbol], getattr(g.ledger, 'trading_day', None)),
            'market_state': market_state.recovery(
                g.quote(self.symbol), self.calendar, g.trade_connected and g.market_connected
            )
            if self.waiting_connection
            else market_state.session(
                g.quote(self.symbol),
                self.calendar,
                connected=g.trade_connected and g.market_connected,
                sync_pending=self.uncertain_since is not None,
            )
            if self.kind != 'backtest'
            else {'code': 'backtest', 'message': '历史回放'},
            'subscriptions': self.subscriptions.summary(),
            'execution': {
                'mode': self.config.get('split_mode', 'official'),
                'targets': self.target_parameters,
                'symbols': sorted(self.subscriptions.quotes),
            },
            'order_aliases': dict(self.order_ids.aliases),
            'data_contract': [
                {
                    'symbol': symbol,
                    'seconds': period,
                    'rows': len(frame),
                    'valid_closed_bars': int((frame.datetime.iloc[:-1] > 0).sum()),
                    'columns': [str(column) for column in frame.columns],
                }
                for (symbol, period), frame in self.frames.items()
            ],
            'strategy_costs': {
                'commission': None if unknown else sum(costs),
                'unknown_trade_count': unknown,
                'scope': '仅本任务成交；未知费用不视为0',
            },
            'research_assumptions': {
                'sdk': tqsdk.__version__,
                'quote_source': source,
                'quote_points': self.quote_points,
                'quote_sha256': self.quote_hash.hexdigest() if self.quote_points else None,
                'requests': list(self.requests),
                'first_quote': self.first_quote,
                'last_quote': self.last_quote,
                'commission_per_lot': self.config.get('commission', 5) if self.kind == 'backtest' else None,
                'extra_slippage': 0 if self.kind == 'backtest' else None,
                'data': '原生滚动K/Tick，volume和持仓量字段不裁剪',
                'matching': 'TqSim对价撮合，不模拟部分成交或真实排队'
                if self.kind == 'backtest'
                else '以服务器实际回报为准',
                'equity_scope': '全账户权益，不能当作单策略收益',
                'signal_confirmation': '由普通Python源码决定；内置收盘策略等待下一根K线',
            },
            'bar_seconds': next(
                (period for (symbol, period), frame in self.frames.items() if frame is self.main_frame()),
                self.config['bar_seconds'],
            ),
            'engine': 'tqsdk',
            'account': g.snapshot()['account'],
            'position': position,
            'target_gap': target_gap(self.target, position, g.quotes[self.symbol])
            if self.signal_context
            else None,
            'quote': g.quote(self.symbol),
            'target': self.target,
            'orders': [o for o in self.rows() if o['order_id'].startswith(self.prefix)],
            'trades': list(self.trades.values()),
            'signals': list(self.signals),
            'candles': list(self.candles),
            'equity': list(self.equity),
            'signal_count': self.signal_count,
            'target_stats': dict(
                calls=self.signal_count, failed=self.failed_targets, changes=self.target_changes
            ),
            'order_context': dict(self.order_context),
            'trade_count': len(self.trades),
            'quote_updates': self.quote_updates,
            'recoveries': list(self.recoveries),
            'recheck_pending': self.recheck_before,
            'timeframes': {
                f'{symbol}@{period}': period
                for (symbol, period), frame in self.frames.items()
                if frame is not self.main_frame()
            },
            'console': list(self.messages),
            'started_at': self.started,
            'updated_at': time.time(),
            'waiting_market': self.kind != 'backtest' and quote_age(g.quote(self.symbol)) > 10,
        }


def run(task_id: str) -> None:
    """执行原生Python文件；异常、停止和回测结束分别保存真实终态。"""
    from ..worker import persist, safe_error

    task = store.task(task_id)
    if not task or task['command'] or task['status'] not in store.ACTIVE:
        return
    if task['config']['snapshot']['spec'].get('engine') != 'tqsdk':
        store.update(task_id, status='failed', error='旧格式已停用，请将源码改为原生天勤脚本后创建新任务')
        return
    runtime = Runtime(task)
    status, error = 'failed', ''
    output = Output(runtime)
    try:
        # 旧主服务可能仍在内存中，用旧规则生成了快照。禁止按新规则静默重绑。
        if 'binding' in task['config'] and 'contracts' not in task['config']['binding']:
            raise RuntimeError('合约预览格式过旧')
        source = registry.bind_source(
            task['config']['snapshot']['source'], task['config']['params'], task['config']['symbol']
        )
        config = task['config']
        if 'binding' in config:
            binding = registry.binding_report(
                config['snapshot']['source'], config['params'], config['symbol'], config['split_mode']
            )
            if binding != config['binding'] or (
                binding['requires_review'] and config['binding_confirmation'] != binding['digest']
            ):
                raise RuntimeError('合约绑定与已确认快照不一致')
        folder = RUNS / task_id
        folder.mkdir(exist_ok=True)
        file = folder / 'strategy.py'
        file.write_text(source, encoding='utf-8')
        store.update(task_id, status='running')
        store.event(task_id, '天勤原生Python脚本启动；无需平台策略回调')
        runtime.progress.touch('python_strategy', 10)
        with runtime.installed(), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            module = types.ModuleType('__main__')
            runtime.script_scope = module.__dict__
            module.__dict__.update(__file__=str(file), __package__=None, __builtins__=runtime.script_builtins)
            sys.path.insert(0, str(registry.PLUGINS))
            with patch.dict(sys.modules, {'__main__': module}):
                exec(compile(source, str(file), 'exec'), module.__dict__)
        if config.get('exit_order'):
            runtime.controls()
            runtime.flatten = True
            runtime.close(runtime.api)
        status = 'completed' if task['kind'] == 'backtest' else 'stopped'
    except BacktestFinished:
        runtime.finished, status = True, 'completed'
    except ScriptStopped:
        status = 'cancelled' if task['kind'] == 'backtest' else 'stopped'
    except BaseException as exc:
        runtime.failure = faults.classify(exc)
        error = safe_error(exc)
        obs.exception(
            'NATIVE_SCRIPT_FAILED', '原生策略脚本出现异常，请查看行号及系统日志', exc, task_id=task_id
        )
        status = 'failed' if task['kind'] == 'backtest' else 'needs_attention'
    finally:
        try:
            if runtime.api is not None:
                runtime.close(runtime.api)
        except BaseException as exc:
            runtime.cleanup_error = '停止未确认：SDK连接关闭异常，请核对账户'
            obs.exception('NATIVE_CLOSE_FAILED', runtime.cleanup_error, exc, task_id=task_id)
        # 任一步骤失败都不能跳过其他清理、最后终态和监督关闭。
        for label, cleanup in (
            ('output', output.flush),
            ('discard', lambda: runtime.writer.discard(task_id)),
            ('writer', runtime.writer.close),
        ):
            try:
                cleanup()
            except BaseException as exc:
                runtime.cleanup_error = runtime.cleanup_error or '停止未确认：结果或日志清理失败，请核对账户'
                obs.exception('NATIVE_FINALIZE_FAILED', '独立清理步骤失败：' + label, exc, task_id=task_id)
        result = runtime.last_result
        result['flatten_confirmed'] = bool(
            runtime.flatten
            and not runtime.cleanup_error
            and result.get('position', {}).get('long') == 0
            and result.get('position', {}).get('short') == 0
        )
        result.update(
            engine='tqsdk',
            sdk_version=tqsdk.__version__,
            console=list(runtime.messages),
            updated_at=time.time(),
        )
        result.update(fault=runtime.failure, cleanup_error=runtime.cleanup_error)
        if runtime.cleanup_error:
            status = 'failed' if task['kind'] == 'backtest' else 'needs_attention'
            error = error or runtime.cleanup_error
        try:
            persist(task_id, result, status=status, error=error)
        except BaseException as exc:
            obs.exception(
                'NATIVE_FINAL_SAVE_FAILED',
                '最终保存失败；以独立日志和账户核对为准，不宣称成功',
                exc,
                task_id=task_id,
            )
            try:
                runtime_health.latch(runtime.key, 'final_save_failed')
                (RUNS / task_id / 'terminal-recovery.json').write_text(
                    store.dump({'status': status, 'error': error, 'result': result}), encoding='utf-8'
                )
            except BaseException as fallback:
                obs.exception(
                    'NATIVE_RECOVERY_SAVE_FAILED', '独立恢复副本也未能保存', fallback, task_id=task_id
                )
        finally:
            runtime.progress.close()
            obs.emit(
                'INFO' if not error else 'ERROR',
                'NATIVE_SCRIPT_FINISHED',
                '原生策略进程结束，不自动恢复交易',
                task_id=task_id,
                kind=task['kind'],
                reason_code=status,
            )
            obs.flush(0.3)
