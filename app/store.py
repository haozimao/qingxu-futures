# SQLite 持久化：用短事务保存任务和事件，运行状态与归档位置分开管理。
"""Small durable store. Writers use short transactions and WAL."""

import json
import os
import sqlite3
import time
from contextlib import contextmanager

from .paths import DATA


# 统一生成写入数据库的秒级时间戳。
def now():
    return time.time()


# 将结果转换为 JSON，拒绝 NaN 和无穷值进入持久化数据。
def dump(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


# 为一次短事务创建连接，成功提交，退出时释放文件句柄。
@contextmanager
def connection(timeout=None):
    # 账户工作进程使用更短等待；研究数据库繁忙不能让交易循环卡住二十秒。
    db = sqlite3.connect(
        DATA / 'platform.sqlite3',
        timeout=float(os.environ.get('QUANT_DB_TIMEOUT', '1')) if timeout is None else timeout,
    )
    db.row_factory = sqlite3.Row
    try:
        yield db
        db.commit()
    finally:
        db.close()


@contextmanager
def task_database_session():
    """为服务保留一个空闲连接，避免任务库反复关闭最后一个连接。业务操作仍使用独立短事务。"""
    with connection() as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('SELECT id FROM tasks LIMIT 1').fetchall()
        yield db


# 创建缺失的表和索引；旧任务无需被改写或重新执行。
def init():
    with connection() as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript('''
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS strategies(id TEXT PRIMARY KEY, name TEXT NOT NULL, plugin TEXT NOT NULL, params TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, deleted INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL, config TEXT NOT NULL, result TEXT NOT NULL DEFAULT '{}', command TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', created REAL NOT NULL, updated REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, created REAL NOT NULL, message TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS event_task ON events(task_id,id);
        CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS code_versions(id TEXT PRIMARY KEY, plugin TEXT NOT NULL, revision TEXT NOT NULL, source TEXT NOT NULL, message TEXT NOT NULL, created REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS code_history ON code_versions(plugin,created);
        CREATE TABLE IF NOT EXISTS task_records(task_id TEXT PRIMARY KEY, location TEXT NOT NULL DEFAULT 'active', previous_location TEXT NOT NULL DEFAULT 'active', reviewed_at REAL NOT NULL DEFAULT 0, review_note TEXT NOT NULL DEFAULT '');
        ''')


# 读取平台级状态，缺失时使用明确的默认值。
def meta(key, default=None):
    with connection() as db:
        row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else default


def simulation_calendar():
    """合并已保存的模拟观察日历，跨年重叠部分以较新年度为准。"""
    flags = {}
    for row in rows("SELECT value FROM meta WHERE key GLOB 'simulation_calendar:*' ORDER BY key"):
        flags.update(json.loads(row['value']))
    return flags


# 原子更新平台级状态键，避免先删后写产生空窗。
def put(key, value):
    with connection() as db:
        db.execute(
            'INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
            (key, dump(value)),
        )


# 读取查询结果，并把参数、配置和结果字段解码为普通对象。
def rows(sql, args=()):
    with connection() as db:
        result = [dict(r) for r in db.execute(sql, args)]
    for row in result:
        for key in ('params', 'config', 'result'):
            if key in row:
                row[key] = json.loads(row[key])
    return result


# 读取一条任务，同时合并其归档与核对信息。
def task(task_id):
    # 整理状态独立保存；旧数据库无需改写交易任务表即可兼容归档与核对记录。
    result = rows(TASK_SELECT + ' WHERE t.id=?', (task_id,))
    return result[0] if result else None


# 只允许更新明确列出的任务字段，并更新时间戳。
def update(task_id, **values):
    values['updated'] = now()
    for key in values:
        if key not in ('status', 'result', 'command', 'error', 'updated'):
            raise ValueError(key)
    values = {k: dump(v) if k == 'result' else v for k, v in values.items()}
    with connection() as db:
        if values.get('status') == 'stopped' and 'result' in values:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT command FROM tasks WHERE id=?', (task_id,)).fetchone()
            if row and row[0] == 'flatten' and not json.loads(values['result']).get('flatten_confirmed'):
                values.update(status='needs_attention', error='平仓指令未确认，请立即核对账户持仓和挂单')
        db.execute(
            'UPDATE tasks SET ' + ','.join(k + '=?' for k in values) + ' WHERE id=?',
            (*values.values(), task_id),
        )


# 追加任务事件，保留重要状态变化的时间和说明。
def event(task_id, message):
    with connection() as db:
        db.execute(
            'INSERT INTO events(task_id,created,message) VALUES(?,?,?)', (task_id, now(), message[:1000])
        )


def active_count(kind):
    """活动数量独立于归档筛选，避免查看历史分类时把运行中任务误报为零。"""
    return rows(
        "SELECT COUNT(*) AS total FROM tasks WHERE kind=? AND status IN ('queued','starting','running','stopping')",
        (kind,),
    )[0]['total']


ACTIVE = ('queued', 'starting', 'running', 'stopping')

# 运行状态与记录位置是两个维度，归档不会把失败任务伪装成成功。
TASK_SELECT = "SELECT t.*,COALESCE(r.location,'active') AS location,COALESCE(r.previous_location,'active') AS previous_location,COALESCE(r.reviewed_at,0) AS reviewed_at,COALESCE(r.review_note,'') AS review_note FROM tasks t LEFT JOIN task_records r ON r.task_id=t.id"
