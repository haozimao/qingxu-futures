"""天勤账户观察与数据转换；原生策略独立运行，不再由平台计算交易信号。"""

import asyncio
import hashlib
import math
import os
import time
from datetime import date
from importlib.metadata import version

from tqsdk import BacktestFinished, TqAccount, TqApi, TqAuth, TqBacktest, TqKq, TqNotify, TqSim

from .. import observability as obs
from ..secrets import load, load_live
from ..trading_types import AccountSnapshot, PositionSnapshot

SDK_VERSION = version('tqsdk')


class ReplayFinished(Exception):
    pass


def plain(value):
    """只输出普通数据，非有限数值转空值，账户标识不进入通用快照。"""
    if hasattr(value, 'items'):
        return {
            str(k): plain(v)
            for k, v in value.items()
            if not str(k).startswith('_') and k not in ('user_id', 'account_id')
        }
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if hasattr(value, 'item'):
        return plain(value.item())
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value if isinstance(value, (str, int, float, bool)) or value is None else str(value)


def select(obj, keys):
    return {key: plain(getattr(obj, key, None)) for key in keys.split()}


def audit_identity(kind, login, live=None):
    """账本身份绑定实际账户，不随密码或网页配置版本改变。"""
    value = live['broker_id'] + '\0' + live['account_id'] if kind == 'live' else login['username']
    digest = hashlib.sha256(value.encode()).hexdigest()
    return digest if kind == 'live' else digest[:16]


def verified_identity(live, profile):
    identity = audit_identity('live', {}, live)
    if (
        not live.get('version')
        or live['version'] != profile.get('key')
        or identity != profile.get('identity')
        or profile.get('broker_id') != live['broker_id']
        or profile.get('account_mask') != '****' + live['account_id'][-4:]
    ):
        raise RuntimeError('实盘凭据与账户资料未绑定或已变更，请在本机重新保存并核对账户')
    return identity


def clear_sdk_environment():
    """只清除当前进程继承的SDK插件覆盖项，不修改系统或用户的全局环境。"""
    for key in list(os.environ):
        if key.startswith('TQ_'):
            os.environ.pop(key, None)


class Gateway:
    def __init__(self, kind, config=None):
        if kind == 'live':
            from .tqsdk.capabilities import require_production

            require_production()
        clear_sdk_environment()
        config = config or {}
        login = load()
        options = {}
        if kind == 'simulation':
            self.account = TqKq()
        elif kind == 'live':
            from .. import store

            live = load_live()
            self.profile = store.meta('live_profile', {})
            verified_identity(live, self.profile)
            self.account = TqAccount(live['broker_id'], live['account_id'], live['password'])
        elif kind == 'backtest':
            self.account = TqSim(init_balance=config['balance'])
            options['backtest'] = TqBacktest(
                date.fromisoformat(config['start']), date.fromisoformat(config['end'])
            )
        else:
            raise ValueError('不支持的账户模式')
        self.identity = audit_identity(kind, login, live if kind == 'live' else None)
        self.kind, self.quotes, self.positions = kind, {}, {}
        self.auth = TqAuth(login['username'], login['password'])
        self.api = TqApi(account=self.account, auth=self.auth, debug=False, disable_print=True, **options)
        try:
            if self.account not in self.api._account._account_list or bool(self.api._backtest) != (
                kind == 'backtest'
            ):
                raise RuntimeError('检测到账户模式与启动配置不一致')
            self.account_ref = self.api.get_account()
            self.positions_ref = self.api.get_position()
            self.orders_ref = self.api.get_order()
            self.trades_ref = self.api.get_trade()
            self.notify = TqNotify(self.api)
            self.market_connected = self.trade_connected = True
            self.connection_events = []
        except BaseException:
            try:
                self.api.close()
            except BaseException as cleanup:
                obs.exception(
                    'GATEWAY_INIT_CLEANUP_FAILED', '账户初始化失败后的连接关闭也失败', cleanup, kind=kind
                )
            raise

    def update_connections(self):
        """按SDK的连接身份和事件码识别状态，不依赖服务器域名猜测。"""
        before = self.market_connected, self.trade_connected
        for note in self.notify.get_notifies():
            code, connection = note.get('code'), str(note.get('conn_id', ''))
            if code not in (2019112901, 2019112902, 2019112910, 2019112911):
                continue
            connected = code in (2019112901, 2019112902)
            if connection == 'md':
                self.market_connected = connected
            elif connection.startswith('td_'):
                self.trade_connected = connected
            else:
                continue
            if not connected or code == 2019112902:
                self.recheck_at = time.time()
            if not hasattr(self, 'connection_events'):
                self.connection_events = []
            self.connection_events = (
                self.connection_events
                + [
                    {
                        'code': code,
                        'channel': 'market' if connection == 'md' else 'trade',
                        'connected': connected,
                        'time': time.time(),
                    }
                ]
            )[-20:]
        if before != (self.market_connected, self.trade_connected):
            obs.emit(
                'INFO' if self.market_connected and self.trade_connected else 'WARNING',
                'CONNECTION_CHANGED',
                '行情或交易连接状态发生变化',
                kind=self.kind,
                reason_code='connected'
                if self.market_connected and self.trade_connected
                else 'market_down'
                if not self.market_connected
                else 'trade_down',
            )

    def tick(self, timeout=0.25):
        try:
            updated = self.api.wait_update(deadline=time.time() + timeout)
            if self.kind != 'backtest':
                self.update_connections()
            return updated
        except BacktestFinished:
            raise ReplayFinished() from None

    def snapshot(self) -> AccountSnapshot:
        account = select(
            self.account_ref,
            'balance available ctp_available margin frozen_margin float_profit close_profit commission risk_ratio currency pre_balance deposit withdraw',
        )
        positions = [
            select(
                p,
                'exchange_id instrument_id pos pos_long pos_short pos_long_today pos_long_his pos_short_today pos_short_his float_profit margin last_price open_price_long open_price_short',
            )
            for p in self.positions_ref.values()
            if p.pos_long or p.pos_short
        ]
        orders = [
            select(
                o,
                'order_id exchange_order_id exchange_id instrument_id direction offset volume_orign volume_left limit_price status last_msg insert_date_time is_error',
            )
            for o in self.orders_ref.values()
        ]
        trades = [
            select(
                t,
                'trade_id exchange_trade_id order_id exchange_id instrument_id direction offset price volume commission trade_date_time',
            )
            for t in self.trades_ref.values()
        ]
        for trade in trades:
            trade['commission_status'] = 'unknown' if trade['commission'] is None else 'reported'
        return {'account': account, 'positions': positions, 'orders': orders, 'trades': trades}

    def position(self, symbol: str) -> PositionSnapshot:
        p = self.positions[symbol]
        return {
            'net': p.pos,
            'long': p.pos_long,
            'short': p.pos_short,
            'today': p.pos_long_today,
            'history': p.pos_long_his,
            'short_today': p.pos_short_today,
            'short_history': p.pos_short_his,
        }

    def quote(self, symbol):
        return select(
            self.quotes[symbol],
            'datetime last_price ask_price1 bid_price1 price_tick volume_multiple underlying_symbol trading_time expire_datetime upper_limit lower_limit',
        )

    @staticmethod
    def order_limits(quote, offset, market=False):
        """平仓使用通用限制；开仓再叠加SDK实际存在的开仓专用限制。"""
        suffix = 'market' if market else 'limit'

        def positive(name):
            value = getattr(quote, name, None)
            return int(value) if type(value) in (int, float) and math.isfinite(value) and value > 0 else None

        minima = [positive('min_' + suffix + '_order_volume')]
        maxima = [positive('max_' + suffix + '_order_volume')]
        if offset == 'OPEN':
            minima.append(positive('open_min_' + suffix + '_order_volume'))
            maxima.append(positive('open_max_' + suffix + '_order_volume'))
        if not any(minima) or not any(maxima):
            raise ValueError('委托手数限制元数据未知，请等待完整合约信息后再运行')
        low, high = max(v for v in minima if v), min(v for v in maxima if v)
        if low > high:
            raise ValueError('委托手数限制元数据相互冲突')
        return low, high

    def start_catalogue(self):
        self.catalogue_progress = {'state': 'loading', 'loaded': 0, 'total': None}
        return self.api.create_task(self._catalogue())

    async def _catalogue(self):
        """目录查询协作运行，失败不拖垮账户更新循环。"""

        async def fetch():
            symbols = list(
                await self.api.query_quotes(
                    ins_class='FUTURE', exchange_id=['SHFE', 'DCE', 'CZCE', 'INE', 'GFEX', 'CFFEX']
                )
            )
            self.catalogue_progress['total'] = len(symbols)
            records = []
            for offset in range(0, len(symbols), 500):
                frame = await self.api.query_symbol_info(symbols[offset : offset + 500])
                for row in frame.to_dict('records'):
                    records.append(
                        {
                            key: plain(row.get(key))
                            for key in (
                                'instrument_id',
                                'instrument_name',
                                'exchange_id',
                                'product_id',
                                'volume_multiple',
                                'expired',
                                'expire_datetime',
                                'delivery_year',
                                'delivery_month',
                            )
                        }
                    )
                self.catalogue_progress['loaded'] = len(records)
            return records

        try:
            return {'records': await asyncio.wait_for(fetch(), timeout=180)}
        except Exception:
            return {'error': '天勤合约目录查询失败，请检查账户连接与权限'}

    def close(self):
        self.api.close()
