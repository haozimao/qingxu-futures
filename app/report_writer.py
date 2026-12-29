"""非关键展示快照异步合并写入；线程变慢不会在账户循环中等待磁盘。"""

import queue
import threading
import time

from . import observability as obs
from . import store
from .paths import RUNS


class ReportWriter:
    def __init__(self):
        self.pending = {}
        self.condition = threading.Condition()
        self.closed = False
        self.fault = False
        self.busy_since = 0
        self.mirrors = queue.Queue(maxsize=16)
        self.thread = threading.Thread(target=self.run, name='snapshot-writer', daemon=True)
        self.thread.start()
        self.mirror_thread = threading.Thread(
            target=self.mirror_run, name='optional-json-writer', daemon=True
        )
        self.mirror_thread.start()

    def submit(self, key, value):
        if key.startswith('mirror:'):
            try:
                self.mirrors.put_nowait((key[7:], value))
            except queue.Full:
                obs.emit('WARNING', 'RESULT_MIRROR_DROPPED', '可选结果副本队列已满，数据库结果保留')
            return
        with self.condition:
            if len(self.pending) >= 32 and key not in self.pending:
                self.fault = True
                return
            # 同一任务的旧展示快照可由较新快照覆盖，交易审计另行逐笔追加。
            self.pending[key] = value
            self.condition.notify()

    def run(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.pending or self.closed, timeout=0.5)
                if self.closed and not self.pending:
                    return
                if not self.pending:
                    continue
                key = next(iter(self.pending))
                value = self.pending.pop(key)
            try:
                self.busy_since = time.monotonic()
                if key.startswith('task:'):
                    tid = key[5:]
                    with store.connection() as db:
                        db.execute(
                            "UPDATE tasks SET result=?,updated=? WHERE id=? AND status IN ('queued','starting','running','stopping')",
                            (store.dump(value), store.now(), tid),
                        )
                else:
                    store.put(key, value)
            except Exception as exc:
                self.fault = True
                obs.exception('SNAPSHOT_WRITE_FAILED', '展示快照保存失败，请检查数据库和磁盘', exc)
            finally:
                self.busy_since = 0

    def mirror_run(self):
        """JSON副本单独写入，即使杀毒软件或慢磁盘占用也不堵住数据库快照。"""
        while not self.closed or not self.mirrors.empty():
            try:
                tid, value = self.mirrors.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                folder = RUNS / tid
                folder.mkdir(exist_ok=True)
                temp = folder / 'result.tmp'
                temp.write_text(store.dump(value), encoding='utf-8')
                temp.replace(folder / 'result.json')
            except Exception:
                obs.emit('WARNING', 'RESULT_MIRROR_FAILED', '可选结果副本写入失败，数据库结果保留')
            finally:
                self.mirrors.task_done()

    def discard(self, task_id):
        with self.condition:
            self.pending.pop('task:' + task_id, None)

    def close(self):
        with self.condition:
            self.pending = {k: v for k, v in self.pending.items() if k.startswith('mirror:')}
            self.closed = True
            self.condition.notify()
        self.thread.join(0.3)
        self.mirror_thread.join(0.1)
