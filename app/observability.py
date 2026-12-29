"""统一脱敏日志：交易线程只入有界队列，滚动文件由独立线程写入。"""

import collections
import json
import logging
import os
import queue
import sys
import threading
import time
import traceback
import uuid
from logging.handlers import RotatingFileHandler

from .paths import LOCAL

LOG_DIR = LOCAL / 'logs'
_sinks = {}
_lock = threading.Lock()
_recent = collections.deque(maxlen=2000)
FIELDS = {
    'task_id',
    'order_id',
    'symbol',
    'kind',
    'phase',
    'exception_type',
    'locations',
    'seconds',
    'reason_code',
    'target',
    'volume',
    'direction',
    'offset',
    'price',
    'event_id',
}


class FileHandler(RotatingFileHandler):
    def handleError(self, record):
        # 标准处理器会吞掉写错误；这里交由 Sink 统计，不打印潜在私有记录。
        raise OSError('日志文件写入失败') from None


class Sink:
    """日志故障不阻塞交易；队列丢弃和磁盘写入错误单独计数供诊断。"""

    def __init__(self, name):
        self.name = name
        self.queue = queue.Queue(maxsize=2048)
        self.dropped = 0
        self.write_errors = 0
        self.stopping = False
        self.handler = None
        self.thread = threading.Thread(target=self.run, name='safe-log-' + name, daemon=True)
        self.thread.start()

    def run(self):
        while not self.stopping or not self.queue.empty():
            try:
                item = self.queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                if self.handler is None:
                    LOG_DIR.mkdir(parents=True, exist_ok=True)
                    self.handler = FileHandler(
                        LOG_DIR / (self.name + '.jsonl'), maxBytes=2_000_000, backupCount=4, encoding='utf-8'
                    )
                self.handler.emit(
                    logging.LogRecord(
                        'qingxu',
                        logging.INFO,
                        '',
                        0,
                        json.dumps(item, ensure_ascii=False, allow_nan=False),
                        (),
                        None,
                    )
                )
            except Exception:
                self.write_errors += 1
            finally:
                self.queue.task_done()


def sink():
    """每个进程独立日志文件，避免多个进程轮转同一文件。"""
    name = os.environ.get('QUANT_LOG_NAME', 'platform')
    with _lock:
        if name not in _sinks:
            _sinks[name] = Sink(name)
    return _sinks[name]


def emit(level, code, message, **fields):
    """message 只传应用内固定说明；不传 SDK 原始响应、异常文本或用户源码。"""
    item = {
        'id': uuid.uuid4().hex,
        'time': time.time(),
        'level': level,
        'code': code,
        'message': message,
        'pid': os.getpid(),
    }
    item.update(
        {
            k: v
            for k, v in fields.items()
            if k in FIELDS and isinstance(v, (str, int, float, bool, type(None)))
        }
    )
    with _lock:
        _recent.append(item)
    target = sink()
    try:
        target.queue.put_nowait(item)
    except queue.Full:
        target.dropped += 1
    return item['id']


def exception(code, message, exc, **fields):
    """保留栈位置但不保存局部变量及异常原文，避免泄漏密码和资金账号。"""
    fields.update(
        exception_type=type(exc).__name__,
        locations=' → '.join(
            f'{os.path.basename(f.filename)}:{f.lineno}:{f.name}'
            for f in traceback.extract_tb(exc.__traceback__)
        ),
    )
    if getattr(exc, 'sqlite_errorname', None):
        fields['reason_code'] = exc.sqlite_errorname
    return emit('ERROR', code, message, **fields)


def read_logs(level='', query='', limit=200):
    """仅枚举允许目录中的结构化日志，尾部有界读取；绝不直接提供私有 SDK 原始日志。"""
    with _lock:
        result = list(_recent)

    def modified(path):
        try:
            return path.stat().st_mtime
        except OSError:
            return 0

    files = sorted(LOG_DIR.glob('*.jsonl*'), key=modified, reverse=True)[:50] if LOG_DIR.exists() else []
    for file in files:
        if not file.is_file() or file.is_symlink():
            continue
        try:
            with file.open('rb') as handle:
                handle.seek(0, 2)
                size = handle.tell()
                handle.seek(max(0, size - 256_000))
                if size > 256_000:
                    handle.readline()
                lines = handle.read().decode('utf-8', errors='replace').splitlines()[-500:]
            for line in lines:
                try:
                    item = json.loads(line)
                except (ValueError, TypeError):
                    continue
                result.append(item)
        except OSError:
            continue
    result = {row['id']: row for row in result if 'id' in row}
    values = [
        row
        for row in result.values()
        if (not level or row.get('level') == level)
        and (not query or query.casefold() in json.dumps(row, ensure_ascii=False).casefold())
    ]
    return sorted(values, key=lambda row: row.get('time', 0), reverse=True)[:limit]


def flush(timeout=2):
    """只在退出和测试中短暂等待，不在下单路径等待日志落盘。"""
    deadline = time.monotonic() + timeout
    with _lock:
        targets = list(_sinks.values())
    while any(s.queue.unfinished_tasks for s in targets) and time.monotonic() < deadline:
        time.sleep(0.01)


def status():
    with _lock:
        targets = list(_sinks.items())
    return {
        name: {
            'alive': s.thread.is_alive(),
            'queued': s.queue.qsize(),
            'dropped': s.dropped,
            'write_errors': s.write_errors,
        }
        for name, s in targets
    }


class DependencyHandler(logging.Handler):
    def emit(self, record):
        if record.exc_info and record.exc_info[1]:
            exception('DEPENDENCY_EXCEPTION', '依赖库报告异常，请核对栈位置及运行状态', record.exc_info[1])
        else:
            emit('WARNING', 'DEPENDENCY_WARNING', '依赖库报告告警，请结合连接和账户状态检查')


def install_hooks():
    """未处理线程异常和事件循环告警也进入统一日志，不输出异常原文。"""
    sys.excepthook = lambda typ, value, tb: exception('PROCESS_UNHANDLED', '进程发生未处理异常', value)
    threading.excepthook = lambda args: exception(
        'THREAD_UNHANDLED', '后台线程发生未处理异常', args.exc_value
    )
    for name in ('asyncio', 'TqApi'):
        logger = logging.getLogger(name)
        logger.handlers = [DependencyHandler(level=logging.WARNING)]
        logger.propagate = False
