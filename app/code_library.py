# 源码版本库：哈希防止并发覆盖，删除模板仍保留历史版本。
"""Atomic source editing, optimistic concurrency and durable revision history."""

import threading
import time
import uuid

from . import registry, store

LOCK = threading.RLock()


class Conflict(ValueError):
    pass


# 读取当前策略源码、修订号和历史版本索引。
def read(plugin):
    # 文件与历史索引一起读，避免保存并发时读到新旧混合的版本快照。
    with LOCK:
        return _read(plugin)


def _read(plugin):
    registry.check_name(plugin)
    path = registry.PLUGINS / (plugin + '.py')
    if not path.exists():
        raise FileNotFoundError(plugin)
    source = path.read_text(encoding='utf-8')
    try:
        spec = registry.inspect_source(source)
        error = None
    except registry.SourceError as exc:
        spec = None
        error = {'message': str(exc), 'line': exc.line, 'column': exc.column}
    versions = store.rows(
        'SELECT id,revision,message,created FROM code_versions WHERE plugin=? ORDER BY created DESC LIMIT 80',
        (plugin,),
    )
    return {
        'plugin': plugin,
        'source': source,
        'revision': registry.revision(source),
        'spec': spec,
        'error': error,
        'versions': versions,
    }


# 用源码哈希检查并发写入，保留旧版本后原子替换模板。
def save(plugin, source, base_revision, message=''):
    registry.check_name(plugin)
    spec = registry.inspect_source(source)
    registry.validate_spec(spec, {})
    with LOCK:
        path = registry.PLUGINS / (plugin + '.py')
        old = path.read_text(encoding='utf-8') if path.exists() else None
        current = registry.revision(old) if old is not None else None
        if current != base_revision:
            raise Conflict('源码已在别处修改，请先重新加载；当前草稿不会被覆盖')
        rev = registry.revision(source)
        if rev == current:
            return read(plugin)
        temp = path.with_suffix('.' + uuid.uuid4().hex + '.tmp')
        temp.write_text(source, encoding='utf-8')
        try:
            with store.connection() as db:
                if (
                    old is not None
                    and not db.execute(
                        'SELECT 1 FROM code_versions WHERE plugin=? AND revision=?', (plugin, current)
                    ).fetchone()
                ):
                    db.execute(
                        'INSERT INTO code_versions VALUES(?,?,?,?,?,?)',
                        (uuid.uuid4().hex, plugin, current, old, '编辑前版本', time.time() - 0.001),
                    )
                db.execute(
                    'INSERT INTO code_versions VALUES(?,?,?,?,?,?)',
                    (uuid.uuid4().hex, plugin, rev, source, message.strip()[:200] or '网页保存', time.time()),
                )
                temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
    return read(plugin)


# 先检查引用和活动任务，再把源码留档后移除当前模板。
def remove(plugin, base_revision):
    registry.check_name(plugin)
    with LOCK:
        current = read(plugin)
        if current['revision'] != base_revision:
            raise Conflict('源码已修改，请重新加载后再删除')
        with store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM strategies WHERE plugin=? AND deleted=0', (plugin,)).fetchone():
                raise Conflict('请先删除关联的策略实例，再删除源码模板；历史结果保留')
            if db.execute(
                "SELECT 1 FROM tasks WHERE json_extract(config,'$.plugin')=? AND status IN ('queued','starting','running','stopping')",
                (plugin,),
            ).fetchone():
                raise Conflict('请先停止该模板的活动任务')
            db.execute(
                'INSERT INTO code_versions VALUES(?,?,?,?,?,?)',
                (uuid.uuid4().hex, plugin, current['revision'], current['source'], '删除前存档', time.time()),
            )
            (registry.PLUGINS / (plugin + '.py')).unlink()


# 按版本标识读取历史源码，不允许跨模板读取。
def history_source(plugin, version_id):
    registry.check_name(plugin)
    rows = store.rows('SELECT * FROM code_versions WHERE plugin=? AND id=?', (plugin, version_id))
    if not rows:
        raise FileNotFoundError(version_id)
    return rows[0]
