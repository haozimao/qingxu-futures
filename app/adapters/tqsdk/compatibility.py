"""仅在策略进程托管导入入口，保留 SDK 定义模块中的原始类。"""

import builtins
import contextlib
import sys
import types
from unittest.mock import patch

import tqsdk
from tqsdk import TqApi
from tqsdk.algorithm import Twap
from tqsdk.lib import TargetPosScheduler, TargetPosTask

from .order_mapping import OrderView

SDK_VERSION = "3.10.6"


class HostedMixin:
    @contextlib.contextmanager
    def installed(self):
        """仅当前任务进程替换SDK入口，源码仍导入官方路径，不改安装包。"""
        runtime = self

        class HostedApi(TqApi):
            def __init__(self, *args, **kwargs):
                runtime.open(self, args, kwargs)

            def wait_update(self, deadline=None, _task=None):
                return runtime.wait(self, deadline, _task)

            def insert_order(self, *args, **kwargs):
                caller = sys._getframe(1).f_globals.get('__name__', '')
                return runtime.insert(self, args, kwargs, caller.startswith('tqsdk.'))

            def cancel_order(self, order_or_order_id, account=None):
                return runtime.cancel(self, order_or_order_id, account)

            def get_order(self, order_id=None, account=None):
                if order_id is not None:
                    return TqApi.get_order(self, runtime.order_ids.resolve(order_id), account)
                orders = TqApi.get_order(self, None, account)
                if sys._getframe(1).f_globals.get('__name__', '').startswith('tqsdk.'):
                    return orders
                return OrderView(orders, runtime.order_ids)

            def get_kline_serial(self, symbol, duration_seconds, *args, **kwargs):
                return runtime.subscribe(self, 'bars', symbol, duration_seconds, *args, **kwargs)

            def get_tick_serial(self, symbol, *args, **kwargs):
                return runtime.subscribe(self, 'ticks', symbol, 0, *args, **kwargs)

            def get_quote(self, symbol):
                runtime.check_subscription(symbol)
                runtime.subscriptions.quote(symbol)
                return TqApi.get_quote(self, symbol)

            def get_quote_list(self, symbols):
                runtime.check_subscription(symbols)
                runtime.subscriptions.quote(symbols)
                return TqApi.get_quote_list(self, symbols)

            def get_settlement_info(self, *args, **kwargs):
                raise RuntimeError('结算查询为同步非实时接口，请在交易任务之外使用独立结算核对工具')

            def close(self):
                return runtime.close(self)

            def copy(self):
                raise RuntimeError('当前原生任务使用一个SDK会话，不使用跨线程副本下单')

        def check_owner(base):
            owner = runtime.controller
            if (
                owner is not None
                and not owner.is_finished()
                and not (base is TargetPosTask and isinstance(owner, TargetPosTask))
            ):
                raise RuntimeError('同一合约已有调仓控制器，请取消并等待退出')

        class HostedTargetMeta(type(TargetPosTask)):
            def __call__(cls, *args, **kwargs):
                if runtime.ready:
                    args, kwargs = runtime.target_options(args, kwargs)
                # 调度器的分段子任务走同一官方单例，不占用第二个顶层入口。
                internal = sys._getframe(1).f_code is TargetPosScheduler._run.__code__
                if not internal:
                    check_owner(TargetPosTask)
                instance = super().__call__(*args, **kwargs)
                if not internal:
                    runtime.controller = instance
                return instance

        class HostedTarget(TargetPosTask, metaclass=HostedTargetMeta):
            def __init__(self, *args, **kwargs):
                if runtime.manual_used:
                    raise RuntimeError('同一任务不能混用手工下单与TargetPosTask')
                super().__init__(*args, **kwargs)
                runtime.helpers.append(self)
                runtime.target_parameters = dict(
                    min_volume=getattr(self, '_min_volume', None),
                    max_volume=getattr(self, '_max_volume', None),
                    support_open_min_volume=getattr(self, '_support_open_min_volume', False),
                )

            def set_target_volume(self, volume):
                return runtime.signal(
                    self._symbol, volume, super().set_target_volume, sys._getframe(1).f_locals
                )

        def tracked_helper(base):
            class HostedHelper(base):
                def __init__(self, *args, **kwargs):
                    if runtime.manual_used:
                        raise RuntimeError('同一任务不能混用手工下单与调仓工具')
                    symbol = args[1] if len(args) > 1 else kwargs.get('symbol')
                    if runtime.ready and symbol != runtime.symbol:
                        raise RuntimeError('调仓工具交易合约与本次选择不一致')
                    check_owner(base)
                    super().__init__(*args, **kwargs)
                    runtime.signal_context = None
                    runtime.controller = self
                    runtime.helpers.append(self)

            return HostedHelper

        with contextlib.ExitStack() as stack:
            # 不修改tqsdk.api模块自身的TqApi全局名，避免SDK显式super(TqApi,self)递归。
            stack.enter_context(patch('tqsdk.TqApi', HostedApi))
            for module in ('tqsdk', 'tqsdk.lib', 'tqsdk.lib.target_pos_scheduler'):
                stack.enter_context(patch(module + '.TargetPosTask', HostedTarget))
            scheduler = tracked_helper(TargetPosScheduler)
            for module in ('tqsdk', 'tqsdk.lib'):
                stack.enter_context(patch(module + '.TargetPosScheduler', scheduler))
            twap = tracked_helper(Twap)
            for module in ('tqsdk.algorithm',):
                stack.enter_context(patch(module + '.Twap', twap))
            # SDK部分实现使用显式super(类名,self)，定义模块内的类名必须保留原值。
            proxies = {}
            for name, values in {
                'tqsdk.api': {'TqApi': HostedApi},
                'tqsdk.lib.target_pos_task': {'TargetPosTask': HostedTarget},
                'tqsdk.lib.target_pos_scheduler': {'TargetPosScheduler': scheduler},
                'tqsdk.algorithm.twap': {'Twap': twap},
            }.items():
                module = types.ModuleType(name)
                module.__dict__.update(sys.modules[name].__dict__)
                module.__dict__.update(values)
                proxies[name] = module
            root_module = types.ModuleType('tqsdk')
            root_module.__dict__.update(tqsdk.__dict__)
            root_module.api = proxies['tqsdk.api']
            for name in ('lib', 'algorithm'):
                module = types.ModuleType('tqsdk.' + name)
                module.__dict__.update(sys.modules['tqsdk.' + name].__dict__)
                for key, value in proxies.items():
                    if key.rsplit('.', 1)[0] == 'tqsdk.' + name:
                        setattr(module, key.rsplit('.', 1)[-1], value)
                setattr(root_module, name, module)
            original_import = builtins.__import__

            def script_import(name, globals=None, locals=None, fromlist=(), level=0):
                module = original_import(name, globals, locals, fromlist, level)
                if level == 0 and name in proxies:
                    return proxies[name] if fromlist else root_module
                if level == 0 and (name == 'tqsdk' or name.startswith('tqsdk.') and not fromlist):
                    return root_module
                return module

            runtime.script_builtins = {**vars(builtins), '__import__': script_import}
            yield
