# 进程管理：只控制本平台子进程；仅对逐任务选择的断点安排一次复核。
import os
import subprocess
import sys
import threading
import time
import uuid

import psutil

from . import observability as obs
from . import recovery, runtime_health, store
from .paths import LOCAL, ROOT
from .secrets import FILE


class Manager:
    # 中断遗留运行状态；模拟可连接，实盘必须等待用户显式发起。
    def __init__(self):
        self.children = {}
        self.child_kinds = {}
        self.broker = None
        self.live_broker = None
        self.live_restarting = False
        self.running = True
        self.restarting = False
        self.lock = threading.RLock()
        self.logs = []
        self.resumes = set(store.meta('resume_shutdown', []))
        self.resumes.update(recovery.restart_ids())
        if os.environ.get('QUANT_MANUAL_CONNECT') == '1' and (
            self.resumes
            or store.rows(
                "SELECT 1 FROM tasks WHERE status IN ('queued','starting','running','stopping') LIMIT 1"
            )
        ):
            raise RuntimeError('手动连接模式启动前须先核对活动任务与恢复队列')
        store.put('resume_shutdown', [])
        self.worker_ids = {}
        self.supervisor_instance = uuid.uuid4().hex
        store.put('broker_stop', False)
        store.put('broker', {'state': 'disconnected', 'updated_at': time.time()})
        store.put('live_broker_stop', False)
        store.put(
            'live_broker', {'state': 'disconnected', 'account_type': 'TqAccount', 'updated_at': time.time()}
        )
        with store.connection() as db:
            db.execute(
                "UPDATE tasks SET status='interrupted', error='平台上次运行中断；未自动恢复，请先核对快期账户', updated=? WHERE status IN ('queued','starting','running','stopping')",
                (time.time(),),
            )
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()
        self.watchdog = threading.Thread(target=self.monitor, name='broker-watchdog', daemon=True)
        self.watchdog.start()

    # 以当前解释器启动独立后台进程，保存父进程身份与私有日志。
    def spawn(self, args, label):
        log = open(LOCAL / (label + '.log'), 'a', encoding='utf-8')
        env = os.environ.copy()
        # 当前子进程不继承编辑器插件的账户/回测覆盖参数。
        env = {k: v for k, v in env.items() if not k.startswith('TQ_')}
        env['PYTHONIOENCODING'] = 'utf-8'
        env['QUANT_PARENT_PID'] = str(os.getpid())
        env['QUANT_PARENT_CREATED'] = str(psutil.Process(os.getpid()).create_time())
        env['QUANT_LOG_NAME'] = label
        env['QUANT_WORKER_ID'] = uuid.uuid4().hex
        env['QUANT_SUPERVISOR_INSTANCE'] = self.supervisor_instance
        self.worker_ids[label] = env['QUANT_WORKER_ID']
        if args[0] == 'native':
            runtime_health.halt_path('native-' + label).unlink(missing_ok=True)
        if label in ('broker', 'broker-live'):
            key = 'live_broker' if label == 'broker-live' else 'broker'
            # 只有用户发起重连、且旧进程已退出后，才清除旧熔断标记。
            runtime_health.halt_path(key).unlink(missing_ok=True)
        try:
            return subprocess.Popen(
                [sys.executable, '-u', '-m', 'app.worker', *args],
                cwd=ROOT,
                stdout=log,
                stderr=log,
                env=env,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
        finally:
            log.close()  # 子进程已复制句柄，父进程无需为每次回测永久保留文件描述符。

    # 监控子进程退出并领取排队回测，不自动重启实盘连接。
    def loop(self):
        """监督线程自身的异常必须可见并恢复循环，不能静默死亡。"""
        while self.running:
            try:
                self.run_loop()
            except Exception as exc:
                obs.exception('SUPERVISOR_FAILED', '进程管理循环异常，暂停一秒后重新检查', exc)
                time.sleep(1)

    def monitor(self):
        """监督账户观察与所有原生脚本；监督自身遇到磁盘故障也不能静默退出。"""
        while self.running:
            try:
                if self.monitor_once():
                    runtime_health.publish_supervisor(self.supervisor_instance)
            except Exception as exc:
                obs.exception('WATCHDOG_FAILED', '监督检查异常，继续检查；请核对账户及磁盘', exc)
            time.sleep(0.5)

    def monitor_once(self):
        healthy = True
        with self.lock:
            targets = [('broker', 'broker', self.broker), ('live_broker', 'broker-live', self.live_broker)]
            targets.extend(('native-' + tid, tid, proc) for tid, proc in self.children.items())
        for key, label, process in targets:
            if process is None or process.poll() is not None:
                continue
            try:
                progress = runtime_health.read(key)
                elapsed = time.time() - psutil.Process(process.pid).create_time()
                if progress.get('instance') != self.worker_ids.get(label):
                    if elapsed > 100:
                        runtime_health.latch(key, 'missing_progress')
                    if key.startswith('native-') and elapsed > 130:
                        self.terminate_script(label, process, '原生进程没有有效进度，停止未确认')
                    continue
                blocked = progress.get('blocked_seconds', 0)
                budget = progress.get('budget_seconds', 10)
                if time.time() - progress.get('updated_at', 0) > 10 or blocked > budget:
                    runtime_health.latch(key, 'watchdog_timeout')
                if any(
                    not item.get('alive') or item.get('write_errors', 0) > 0
                    for item in progress.get('logs', {}).values()
                ):
                    runtime_health.latch(key, 'log_writer_failure')
                # 一份脚本死循环只影响其自身；宽限期后结束身份匹配的进程，不宣称撤单成功。
                if key.startswith('native-') and (
                    blocked > budget + 35 or time.time() - progress.get('updated_at', 0) > 45
                ):
                    self.terminate_script(
                        label, process, '原生脚本阻塞超时，停止未确认，请核对账户挂单与持仓'
                    )
                if key.startswith('native-') and self.child_kinds.get(label) == 'backtest' and elapsed > 1800:
                    self.terminate_script(label, process, '历史回测达到30分钟硬时限')
            except psutil.Error:
                continue
            except Exception as exc:
                healthy = False
                obs.exception(
                    'WATCHDOG_TARGET_FAILED', '进度检查或熔断写入失败，将继续监督其他进程', exc, task_id=label
                )
        return healthy

    def terminate_script(self, tid, process, message):
        parent = psutil.Process(process.pid)
        command = parent.cmdline()
        if 'app.worker' not in command or tid not in command:
            return
        children = parent.children(recursive=True)
        for child in reversed(children):
            try:
                child.terminate()
            except psutil.NoSuchProcess:
                pass
        parent.terminate()
        store.update(
            tid,
            status='interrupted' if self.child_kinds.get(tid) == 'backtest' else 'needs_attention',
            error=message,
        )
        obs.emit('CRITICAL', 'NATIVE_SCRIPT_UNRESPONSIVE', message, task_id=tid)

    def run_loop(self):
        # 本次启动可跳过自动连接，用户主动连接和后续重连仍使用原路径。
        broker_attempted = os.environ.get('QUANT_MANUAL_CONNECT') == '1'
        while self.running:
            for parent in tuple(getattr(self, 'resumes', ())):
                if recovery.attempt(parent):
                    self.resumes.discard(parent)
            with self.lock:
                if self.live_broker and self.live_broker.poll() is not None:
                    if self.live_restarting:
                        store.put('live_broker_stop', False)
                        self.live_broker = self.spawn(['broker', 'live'], 'broker-live')
                        self.live_restarting = False
                    else:
                        self.mark_broker_exit('live_broker', 'live')
                if self.restarting and self.broker and self.broker.poll() is not None:
                    self.broker = None
                    self.restarting = False
                    broker_attempted = False
                    store.put('broker_stop', False)
                if self.broker is not None:
                    broker_attempted = True
                if not broker_attempted and FILE.exists():
                    self.broker = self.spawn(['broker'], 'broker')
                    broker_attempted = True
                if self.broker and self.broker.poll() is not None and not self.restarting:
                    self.mark_broker_exit('broker', 'simulation')
                for tid, proc in list(self.children.items()):
                    if proc.poll() is not None:
                        task = store.task(tid)
                        if task and task['status'] in store.ACTIVE:
                            if recovery.crashed(task):
                                self.resumes.add(tid)
                            store.update(
                                tid,
                                status='interrupted' if task['kind'] == 'backtest' else 'needs_attention',
                                error='原生策略进程意外退出；请检查日志及账户委托持仓',
                            )
                        del self.children[tid]
                        self.child_kinds.pop(tid, None)
                for task in store.rows("SELECT * FROM tasks WHERE status='queued' ORDER BY created"):
                    if len(self.children) >= 12:
                        break
                    if (
                        task['kind'] == 'backtest'
                        and sum(k == 'backtest' for k in self.child_kinds.values()) >= 2
                    ):
                        continue
                    tid = task['id']
                    if tid not in self.children:
                        with store.connection() as db:
                            claimed = db.execute(
                                "UPDATE tasks SET status='starting',updated=? WHERE id=? AND status='queued' AND command=''",
                                (time.time(), tid),
                            ).rowcount
                        if claimed:
                            try:
                                process = self.spawn(['native', tid], tid)
                            except Exception as exc:
                                # 启动失败没有所属进程，不能留下永远无人处理的starting任务。
                                store.update(
                                    tid,
                                    status='failed' if task['kind'] == 'backtest' else 'needs_attention',
                                    error='策略进程创建失败；未自动重试，请检查进程资源与系统日志',
                                )
                                obs.exception(
                                    'NATIVE_PROCESS_START_FAILED',
                                    '策略子进程未能创建，不自动重新提交',
                                    exc,
                                    task_id=tid,
                                    kind=task['kind'],
                                )
                            else:
                                self.child_kinds[tid] = task['kind']
                                self.children[tid] = process
            time.sleep(0.5)

    # 账户进程异常退出时标记连接失败，并提醒核对委托和持仓。
    def mark_broker_exit(self, key, kind):
        b = store.meta(key, {})
        active = store.rows(
            "SELECT id FROM tasks WHERE kind=? AND status IN ('queued','starting','running','stopping') LIMIT 1",
            (kind,),
        )
        # 即使工作进程已把连接标为 failed，也必须清理残留的活动任务状态。
        if b.get('state') in ('connected', 'connecting', 'reconnecting') or active:
            obs.emit('ERROR', 'BROKER_PROCESS_EXITED', '账户进程异常退出，不自动恢复交易', kind=kind)
            store.put(
                key,
                {
                    **b,
                    'state': 'failed',
                    'error': '账户进程已退出；请核对委托与持仓后重新连接',
                    'updated_at': time.time(),
                },
            )
            with store.connection() as db:
                db.execute(
                    "UPDATE tasks SET status='needs_attention',error='账户进程意外退出；请核对委托与持仓',updated=? WHERE kind=? AND status IN ('queued','starting','running','stopping')",
                    (time.time(), kind),
                )

    # 只响应用户显式的实盘重连请求，先结束旧连接再建立新连接。
    def reconnect_live(self):
        with self.lock:
            store.put(
                'live_broker', {'state': 'connecting', 'account_type': 'TqAccount', 'updated_at': time.time()}
            )
            if self.live_broker and self.live_broker.poll() is None:
                store.put('live_broker_stop', True)
                self.live_restarting = True
            else:
                store.put('live_broker_stop', False)
                self.live_broker = self.spawn(['broker', 'live'], 'broker-live')

    # 重建模拟连接，不接管任何历史任务或已有持仓。
    def reconnect(self):
        with self.lock:
            if self.broker and self.broker.poll() is None:
                store.put('broker_stop', True)
                self.restarting = True
            else:
                store.put('broker_stop', False)
                self.broker = self.spawn(['broker'], 'broker')

    def force_disconnect(self, kind):
        """只在已熔断且用户明确确认后结束捕获的账户进程树；不宣称委托已撤销。"""
        with self.lock:
            key = 'live_broker' if kind == 'live' else 'broker'
            if not runtime_health.halt_path(key).exists():
                raise ValueError('请先禁止新增交易并停止，再决定是否强制断开')
            # 每份原生策略已有自己的SDK连接，强制断开也要覆盖对应任务进程。
            for tid, child in list(self.children.items()):
                if self.child_kinds.get(tid) == kind and child.poll() is None:
                    self.terminate_script(
                        tid, child, '用户强制断开原生策略；撤单及持仓未确认，请核对交易客户端'
                    )
            proc = self.live_broker if kind == 'live' else self.broker
            if proc is None or proc.poll() is not None:
                return
            parent = psutil.Process(proc.pid)
            command = parent.cmdline()
            arguments = command[command.index('app.worker') + 1 :] if 'app.worker' in command else []
            expected = [['broker', 'live']] if kind == 'live' else [['broker'], ['broker', 'simulation']]
            if arguments not in expected:
                raise ValueError('账户进程身份不匹配，未执行断开')
            children = parent.children(recursive=True)
            for child in reversed(children):
                try:
                    child.terminate()
                except psutil.NoSuchProcess:
                    pass
            parent.terminate()
            proc.wait(5)
            self.live_restarting = False if kind == 'live' else self.live_restarting
            if kind == 'simulation':
                self.restarting = False
            obs.emit(
                'CRITICAL',
                'BROKER_FORCED_DISCONNECT',
                '用户强制断开账户进程；不能确认挂单撤销，必须核对交易客户端',
                kind=kind,
            )
            self.mark_broker_exit(key, kind)

    # 停止领取新任务，协调模拟与实盘撤单，超时仅处理已捕获的子进程。
    def shutdown(self):
        self.running = False
        self.thread.join(3)
        if hasattr(self, 'watchdog'):
            self.watchdog.join(1)
        store.put('broker_stop', True)
        store.put('live_broker_stop', True)
        store.put('resume_shutdown', recovery.restart_ids())
        with store.connection() as db:
            db.execute(
                "UPDATE tasks SET status=CASE WHEN kind='backtest' THEN 'cancelled' ELSE 'stopped' END,command='stop',updated=? WHERE status='queued'",
                (time.time(),),
            )
            db.execute(
                "UPDATE tasks SET command=CASE WHEN command='flatten' THEN 'flatten' ELSE 'stop' END,status='stopping' WHERE status IN ('queued','starting','running','stopping')"
            )
        processes = (
            [*self.children.values()]
            + ([self.broker] if self.broker else [])
            + ([self.live_broker] if self.live_broker else [])
        )
        deadline = time.time() + 38
        while any(p.poll() is None for p in processes) and time.time() < deadline:
            time.sleep(0.25)
        for p in processes:
            if p.poll() is None:
                # Windows venv launchers have a real interpreter child. End only
                # this captured subprocess tree on an unconfirmed timeout.
                try:
                    parent = psutil.Process(p.pid)
                    children = parent.children(recursive=True)
                    for child in reversed(children):
                        try:
                            child.terminate()
                        except psutil.NoSuchProcess:
                            pass
                    p.terminate()
                    p.wait(5)
                    psutil.wait_procs(children, timeout=5)
                except psutil.NoSuchProcess:
                    pass
        with store.connection() as db:
            db.execute(
                "UPDATE tasks SET status='needs_attention',error='停止未确认；请在快期核对委托和持仓',updated=? WHERE status IN ('queued','starting','running','stopping')",
                (time.time(),),
            )
        for log in self.logs:
            log.close()
