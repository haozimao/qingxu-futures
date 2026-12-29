"""停止命令、事件推进与撤平核对。"""

import math
import time

from tqsdk import BacktestFinished, TqApi
from tqsdk.lib import TargetPosTask

from ... import observability as obs
from ... import runtime_health, store
from ..tianqin import plain
from .analytics import costs
from .execution_policy import flatten_options


class ScriptStopped(BaseException):
    """用户停止从原生主循环退出，不伪装成策略报错。"""


class LifecycleMixin:
    def controls(self) -> None:
        """每次SDK等待间隙检查停止、父进程、磁盘故障与独立熔断标记。"""
        if self.cleaning:
            return
        now = time.monotonic()
        if now - self.last_control < 0.2:
            return
        self.last_control = now
        from ...worker import parent_alive

        task = store.task(self.id)
        account_key = 'live_broker' if self.kind == 'live' else 'broker'
        halted = runtime_health.halt_path(self.key).exists() or (
            self.kind != 'backtest' and runtime_health.halt_path(account_key).exists()
        )
        failed_writer = self.writer.fault or not self.writer.thread.is_alive()
        if not runtime_health.supervisor_ok():
            self.stopping = True
            raise RuntimeError('检测到独立监督超过10秒未推进，禁止新增交易并要求核对账户')
        if halted or failed_writer:
            self.stopping = True
            raise RuntimeError('检测到运行熔断或结果存储异常，策略停止并保留持仓，请核对账户')
        if task and task['status'] not in store.ACTIVE and not task['command']:
            self.stopping = True
            raise RuntimeError('检测到任务被标记异常，停止原生脚本并要求核对账户')
        if not task or task['command'] or not parent_alive():
            self.stopping = True
            self.flatten = bool(task and task['command'] == 'flatten')
            raise ScriptStopped()
        if self.kind == 'backtest' and time.time() - self.started > 1800:
            raise TimeoutError('回测达到30分钟运行期限')

    def wait(self, api, deadline=None, _task=None):
        if not self.ready or self.cleaning:
            return TqApi.wait_update(api, deadline=deadline, _task=_task)
        if self.restore_pending and _task is None and 'target_pos' in self.script_scope:
            from ... import resume

            resume.restore(self)
        while True:
            self.controls()
            self.progress.touch('sdk_update', 10)
            self.flush_cancels(api)
            limit = time.time() + 0.25
            if deadline is not None:
                limit = min(limit, deadline)
            try:
                updated = TqApi.wait_update(api, deadline=limit, _task=_task)
            except BacktestFinished:
                self.finished = True
                raise
            self.collect()
            if _task is None and (self.waiting_connection or self.recheck_before is not None):
                if deadline is not None and time.time() >= deadline:
                    self.progress.touch('python_strategy', 10)
                    return False
                continue
            self.progress.touch('python_strategy', 10)
            done = _task is not None and all(
                item.done() for item in (_task if isinstance(_task, list) else [_task])
            )
            if updated or done or deadline is not None and time.time() >= deadline:
                return updated

    def close(self, api: TqApi) -> None:
        """先停原生调仓任务并核对撤单；独立平仓阶段不与原控制器并发。"""
        if self.closed:
            return
        if self.cleaning:
            return
        self.stopping = True
        self.cleaning = True
        self.progress.touch('cleanup', 35)
        try:
            if self.ready and not self.finished:
                for helper in self.helpers:
                    helper.cancel()
                deadline = time.monotonic() + 30
                flatten_helper = None
                while time.monotonic() < deadline:
                    for order in self.rows():
                        if (
                            order['order_id'].startswith(self.prefix)
                            and order['status'] == 'ALIVE'
                            and flatten_helper is None
                        ):
                            self.cancel(api, order['order_id'])
                    self.flush_cancels(api)
                    TqApi.wait_update(api, deadline=time.time() + 0.25)
                    self.collect()
                    alive = [
                        o
                        for o in self.rows()
                        if o['order_id'].startswith(self.prefix) and o['status'] == 'ALIVE'
                    ]
                    helpers_done = all(
                        helper.is_finished() for helper in self.helpers if helper is not flatten_helper
                    )
                    if self.kind != 'backtest' and not self.gateway.trade_connected:
                        continue
                    if alive or not helpers_done or self.uncertain_since is not None:
                        continue
                    position = self.gateway.position(self.symbol)
                    if self.flatten and (self.conflict or (position['long'] and position['short'])):
                        raise RuntimeError("持仓归属冲突，不能确认平仓")
                    if self.flatten and (position['long'] or position['short']):
                        if not self.gateway.trade_connected or not self.gateway.market_connected:
                            continue
                        if flatten_helper is None:
                            self.target = 0
                            flatten_helper = TargetPosTask(
                                api, self.symbol, **flatten_options(self.gateway.quotes[self.symbol])
                            )
                            flatten_helper.set_target_volume(0)
                            self.helpers.append(flatten_helper)
                        continue
                    if flatten_helper:
                        flatten_helper.cancel()
                    break
                else:
                    raise TimeoutError('停止未确认：请在交易客户端核对本任务委托与持仓')
            if self.ready:
                self.last_result = self.result()
                if self.gateway.ledger:
                    self.gateway.ledger.capture(self.gateway.snapshot())
                    pos = self.gateway.position(self.symbol)
                    quote = self.gateway.quotes[self.symbol]
                    with self.gateway.ledger.order_lock():
                        if self.gateway.risk.config['max_day_volume']:
                            self.gateway.ledger.shared_volume(self.gateway.snapshot()['trades'])
                        self.gateway.ledger.claim(
                            self.id,
                            self.symbol,
                            pos['long'] + pos['short'],
                            self.pending_claims(),
                            quote.last_price if math.isfinite(quote.last_price) else 0,
                            quote.volume_multiple,
                            position=pos,
                            trades=self.gateway.snapshot()['trades'],
                            reason="stop",
                        )
                        self.gateway.ledger.sync(self.id, self.symbol, False)
        except BaseException as exc:
            self.cleanup_error = '停止未确认：请核对委托、成交与持仓'
            obs.exception('NATIVE_CLEANUP_FAILED', self.cleanup_error, exc, task_id=self.id)
        finally:
            try:
                TqApi.close(api)
            finally:
                self.closed = True
                self.cleaning = False
        if self.kind == 'backtest':
            self.last_result.update(
                sim_costs=plain(costs(self.account, self.symbol)),
                statistics=plain(getattr(self.account, 'tqsdk_stat', {})),
                daily=plain(getattr(self.account, 'trade_log', {})),
            )
