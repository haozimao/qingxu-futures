"""会话建立、账户注入、快照校验及失败清理。"""

import hashlib
import math
from datetime import date

import tqsdk
from tqsdk import TqAccount, TqApi, TqAuth, TqBacktest, TqKq, TqNotify, TqSim

from ... import futures, resume, store
from ... import observability as obs
from ...ledger import Ledger
from ...risk import RiskGate
from ...risk import validate as validate_risk
from ...secrets import load, load_live
from ..tianqin import Gateway, audit_identity, clear_sdk_environment, verified_identity
from .capabilities import require_production


class SessionMixin:
    def open(self, api: TqApi, args: tuple, kwargs: dict) -> None:
        """沿用官方构造入口，启动配置明确选择账户；拒绝多会话和多账户绕过。"""
        if self.api is not None:
            raise RuntimeError('一个策略任务只允许一个TqApi会话')
        if self.kind == 'live' and (
            self.config.get('live_confirmation') != '实盘交易'
            or self.config.get('account_key') != store.meta('live_profile', {}).get('key')
        ):
            raise RuntimeError('实盘账户或本次交易确认已改变')
        declared = args[0] if args else kwargs.get('account')
        if isinstance(declared, tqsdk.TqMultiAccount):
            raise ValueError('当前任务为单账户单交易合约；多账户脚本请拆成独立任务')
        if kwargs.get('web_gui') or len(args) > 4 and args[4]:
            raise ValueError('参考GUI请使用独立打开脚本；策略任务不开放未经平台登录的GUI端口')
        # 只处理当前任务进程，阻止VS Code插件环境覆盖本次明确选择的账户模式。
        if self.kind == 'live':
            require_production()
        clear_sdk_environment()
        login = load()
        live = load_live() if self.kind == 'live' else None
        if live:
            verified_identity(live, store.meta('live_profile', {}))
            confirmed = self.config.get('confirmed')
            if (
                not confirmed
                or not confirmed.get('binding')
                or confirmed.get('binding') != self.config.get('binding')
                or (
                    confirmed['account'] != self.config['account_key']
                    or confirmed['bar'] != self.config['bar_seconds']
                    or confirmed['risk'] != validate_risk(store.meta('risk_live', {}))
                    or confirmed['source']
                    != hashlib.sha256(self.config['snapshot']['source'].encode()).hexdigest()
                    or confirmed['params'] != self.config['params']
                    or confirmed['symbol'] != self.symbol
                )
            ):
                raise RuntimeError('实盘启动快照发生变化')
        if self.config.get('identity') and self.config['identity'] != audit_identity(self.kind, login, live):
            raise RuntimeError('账户身份与任务不一致')
        self.secrets = [login['username'], login['password']]
        if live:
            self.secrets += [live['account_id'], live['password']]
        options = {}
        if self.kind == 'backtest':
            self.account = TqSim(init_balance=self.config['balance'])
            options['backtest'] = TqBacktest(
                date.fromisoformat(self.config['start']), date.fromisoformat(self.config['end'])
            )
        elif self.kind == 'simulation':
            self.account = TqKq()
        elif self.kind == 'live':
            self.account = TqAccount(live['broker_id'], live['account_id'], live['password'])
        else:
            raise ValueError('不支持的账户模式')
        if kwargs.get('loop') is not None or len(args) > 6 and args[6] is not None:
            raise ValueError('托管会话不支持自定义事件循环')
        self.progress.touch('connect', 90)
        auth = TqAuth(login['username'], login['password'])
        self.api = api
        try:
            # 构造本身也可能在创建连接后失败，必须与getter失败采用同一清理路径。
            TqApi.__init__(api, account=self.account, auth=auth, debug=False, disable_print=True, **options)
            # 账户类型及回测状态在任何策略委托前再次核实。
            if self.account not in api._account._account_list or bool(api._backtest) != (
                self.kind == 'backtest'
            ):
                raise RuntimeError('检测到账户或回测模式与启动配置不一致，禁止交易')
            # 仅将脚本交给此会话的唯一账户引用映射到确认账户。其余对象仍走 SDK 原校验。
            if declared is not None and hasattr(api._account, '_check_valid'):
                check = api._account._check_valid
                api._account._check_valid = lambda account: check(
                    self.account if account is declared else account
                )
            g = Gateway.__new__(Gateway)
            g.kind, g.api, g.account = self.kind, api, self.account
            g.account_ref, g.positions_ref = TqApi.get_account(api), TqApi.get_position(api)
            g.orders_ref, g.trades_ref = TqApi.get_order(api), TqApi.get_trade(api)
            g.notify, g.market_connected, g.trade_connected = TqNotify(api), True, True
            g.quotes, g.positions, g.sent_orders = {}, {}, {}
            g.ledger = (
                Ledger(self.kind, audit_identity(self.kind, login, live)) if self.kind != 'backtest' else None
            )
            g.risk = RiskGate(store.meta('risk_' + self.kind, {}), g.ledger) if g.ledger else None
            self.gateway = g
            quote = TqApi.get_quote(api, self.symbol)
            g.quotes[self.symbol] = quote
            g.positions[self.symbol] = TqApi.get_position(api, self.symbol)
            pos = g.position(self.symbol)
            if self.kind != 'backtest' and quote.expired:
                raise ValueError('合约已到期')
            exit_order = self.config.get('exit_order')
            restart = self.config.get('resume_from')
            self.initial_fills = resume.fills(self.symbol, g.snapshot())
            if (not restart and not exit_order and (pos['long'] or pos['short'])) or any(
                o['status'] == 'ALIVE' and o['exchange_id'] + '.' + o['instrument_id'] == self.symbol
                for o in g.snapshot()['orders']
            ):
                raise RuntimeError('该合约已有持仓或未完成委托，不能接管原仓')
            if restart:
                from ... import recovery

                self.refresh_calendar()
                resume.verify(self, api, TqApi, restart)
                recovery.check_exit(self, g.position(self.symbol))
                recovery.take_claim(g.ledger, self.id, restart)
            elif exit_order:
                from ... import market_state, recovery

                recovery.check_exit(self, pos)
                self.refresh_calendar()
                if market_state.session(g.quote(self.symbol), self.calendar)['code'] != 'trading':
                    raise RuntimeError('当前休市或报价无效，未发出平仓委托')
                recovery.take_claim(g.ledger, self.id, exit_order)
                self.fill_net = pos['net']
                self.fill_cost = self.fill_net * quote.last_price
            elif g.ledger:
                g.ledger.start_claim(
                    self.id,
                    self.symbol,
                    quote.last_price if math.isfinite(quote.last_price) else 0,
                    quote.volume_multiple,
                    self.config.get('strategy_id'),
                )
            if self.kind == 'backtest':
                self.account.set_commission(self.symbol, self.config.get('commission', 5))
            self.ready = True
            self.subscriptions.quote(self.symbol)
            self.refresh_calendar()
            if g.ledger:
                g.ledger.trading_day = futures.trading_day(self.calendar)
            self.progress.touch('python_strategy', 10)
        except BaseException:
            try:
                TqApi.close(api)
            except BaseException as cleanup:
                obs.exception(
                    'NATIVE_INIT_CLEANUP_FAILED', '初始化失败后的SDK关闭也失败', cleanup, task_id=self.id
                )
            finally:
                self.closed = True
            raise
