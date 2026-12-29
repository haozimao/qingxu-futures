"""只读取两个数据库的文件大小与所在卷可用空间，不打开数据库、不执行检查点或清理。"""

import shutil
import time

from . import store


def size(path, optional=False):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0 if optional else None
    except OSError:
        return None


def sample(baseline=None):
    """主文件缺失或读取失败保留未知，未创建的 WAL 和共享内存文件按零计。"""
    root = store.DATA
    try:
        free = shutil.disk_usage(root).free
    except OSError:
        free = None
    databases = {}
    for name in ('platform', 'audit'):
        main = size(root / (name + '.sqlite3'))
        wal = size(root / (name + '.sqlite3-wal'), True)
        shm = size(root / (name + '.sqlite3-shm'), True)
        total = None if None in (main, wal, shm) else main + wal + shm
        original = baseline['databases'][name]['total'] if baseline else None
        databases[name] = dict(
            main=main,
            wal=wal,
            shm=shm,
            total=total,
            change=None if original is None or total is None else total - original,
        )
    return dict(
        databases=databases,
        free=free,
        sampled_at=time.time(),
        started_at=baseline['sampled_at'] if baseline else None,
    )
