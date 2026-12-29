"""独立于研究数据库的循环进度文件及熔断标记，区分存活和真正推进。"""

import json
import os
import threading
import time
import uuid
from collections import OrderedDict

from . import observability as obs
from .paths import LOCAL

_read_cache = OrderedDict()
_cache_lock = threading.Lock()


def remember(path, payload):
    """仅缓存实际成功读/写的快照；时间戳不变，不能伪造主循环或监督推进。"""
    with _cache_lock:
        _read_cache[str(path)] = payload
        _read_cache.move_to_end(str(path))
        while len(_read_cache) > 64:
            _read_cache.popitem(last=False)


def safe_key(key):
    if not key or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789_-' for c in key):
        raise ValueError('监测标识无效')
    return key


def halt_path(key):
    return LOCAL / ('halt-' + safe_key(key) + '.json')


def replace_progress(temp, path):
    """ReplaceFileW保留打开的读句柄；MoveFileEx覆盖打开文件在Windows上可能失败。"""
    if os.name != 'nt' or not path.exists():
        temp.replace(path)
        return
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.ReplaceFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    kernel.ReplaceFileW.restype = wintypes.BOOL
    if not kernel.ReplaceFileW(str(path), str(temp), None, 2, None, None):
        raise ctypes.WinError(ctypes.get_last_error())


def atomic_json(path, payload):
    """Windows短时文件占用有界重试；永不把半段JSON作为进度发布。"""
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temp.write_text(json.dumps(payload), encoding='utf-8')
        attempt = 0
        while True:
            try:
                replace_progress(temp, path)
                remember(path, payload)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                attempt += 1
                time.sleep(0.01 * attempt)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def read_json(path):
    """共享删除读句柄允许发布者原子替换文件，避免健康检查阻塞健康发布。"""
    if os.name != 'nt':
        return json.loads(path.read_text(encoding='utf-8'))
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    handle = kernel.CreateFileW(str(path), 0x80000000, 7, None, 3, 0x80, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY)
    except BaseException:
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle(handle)
        raise
    with os.fdopen(descriptor, 'r', encoding='utf-8') as file:
        return json.load(file)


def latch(key, code):
    """熔断只禁止新增指令，不重启账户进程，也不假定交易所上的挂单已经撤掉。"""
    path = halt_path(key)
    if not path.exists():
        path.write_text(json.dumps({'time': time.time(), 'code': code}), encoding='utf-8')
        obs.emit(
            'CRITICAL',
            'RUNTIME_HALT',
            '交易循环异常，已禁止新增交易；请核对账户挂单和持仓',
            kind=key,
            reason_code=code,
        )


class Progress:
    def __init__(self, key):
        self.key = safe_key(key)
        self.instance = os.environ.get('QUANT_WORKER_ID', '')
        self.phase = 'initializing'
        self.changed = time.monotonic()
        self.budget = 90
        self.closed = False
        self.thread = threading.Thread(target=self.run, name='progress-' + key, daemon=True)
        self.thread.start()

    def touch(self, phase='loop', budget=10):
        self.phase = phase
        self.budget = budget
        self.changed = time.monotonic()

    def run(self):
        while not self.closed:
            elapsed = time.monotonic() - self.changed
            try:
                if elapsed > self.budget:
                    latch(self.key, 'progress_timeout')
                payload = {
                    'key': self.key,
                    'instance': self.instance,
                    'pid': os.getpid(),
                    'phase': self.phase,
                    'updated_at': time.time(),
                    'blocked_seconds': round(elapsed, 2),
                    'budget_seconds': self.budget,
                    'halted': halt_path(self.key).exists(),
                    'logs': obs.status(),
                }
                atomic_json(LOCAL / ('progress-' + self.key + '.json'), payload)
            except OSError:
                pass
            time.sleep(0.5)

    def close(self):
        self.closed = True


def read(key):
    path = LOCAL / ('progress-' + safe_key(key) + '.json')
    for attempt in range(3):
        try:
            payload = read_json(path)
            if not isinstance(payload, dict):
                break
            remember(path, payload)
            return payload
        except (OSError, ValueError):
            if attempt < 2:
                time.sleep(0.002)
    # 原子替换仍可能有短暂共享冲突，使用上一份成功快照；调用方继续按原时间戳检查过期。
    with _cache_lock:
        return dict(_read_cache.get(str(path), {}))


def guard(key):
    if halt_path(key).exists():
        raise RuntimeError('检测到运行熔断，禁止新增交易；请在诊断页核对后重新连接')


def publish_supervisor(instance):
    """必须由监督循环本身调用，不使用另一个线程代替它发布健康。"""
    atomic_json(
        LOCAL / 'progress-supervisor.json',
        {'instance': instance, 'updated_at': time.time(), 'pid': os.getpid()},
    )


def supervisor_ok():
    expected = os.environ.get('QUANT_SUPERVISOR_INSTANCE')
    if not expected:
        return True  # 离线工具未由平台监督启动。
    state = read('supervisor')
    return state.get('instance') == expected and time.time() - state.get('updated_at', 0) <= 10
