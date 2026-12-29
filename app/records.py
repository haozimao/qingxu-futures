# 历史记录管理：归档、回收和异常核对不会向交易账户发送订单。
"""平台记录的归档、回收及异常核对；不向账户发送任何交易指令。"""

import re
import time

from . import store
from .paths import RUNS


class RecordError(Exception):
    """可直接在网页展示的业务错误，区别于数据库或文件系统异常。"""


def account_check(task):
    """用当前账户快照核对原任务合约，绝不能拿旧结果当作当前空仓证明。"""
    if task['kind'] == 'backtest':
        return {
            'connected': True,
            'clear': True,
            'symbol': task['config']['symbol'],
            'message': '历史回测不涉及服务器账户',
        }
    key = 'live_broker' if task['kind'] == 'live' else 'broker'
    broker = store.meta(key, {})
    symbol = task['result'].get('symbol') or task['config'].get('resolved_symbol') or task['config']['symbol']
    connected = broker.get('state') == 'connected' and time.time() - broker.get('updated_at', 0) <= 10
    same_account = task['kind'] != 'live' or bool(
        task['config'].get('account_key') and task['config']['account_key'] == broker.get('account_key')
    )
    identity = task['config'].get('identity')
    if identity:
        same_account = broker.get('identity') == identity
    # 老任务若只保留主连代码，无法据此排除实际合约持仓，必须人工核对。
    resolved = not symbol.startswith('KQ.')

    def matches(row: dict) -> bool:
        return row.get('exchange_id', '') + '.' + row.get('instrument_id', '') == symbol

    positions = [
        p for p in broker.get('positions', []) if matches(p) and (p.get('pos_long') or p.get('pos_short'))
    ]
    orders = [o for o in broker.get('orders', []) if matches(o) and o.get('status') == 'ALIVE']
    clear = connected and same_account and resolved and not positions and not orders
    if not connected:
        message = '账户未连接或快照过期，请先重新连接并刷新核对'
    elif not same_account:
        message = '当前实盘连接与原任务账户不一致，请连接原账户后核对'
    elif not resolved:
        message = '缺少原任务的实际合约信息，不能自动确认账户已清理'
    elif positions or orders:
        message = '该合约仍有持仓或未完成委托，请先在交易客户端处理'
    else:
        message = '当前账户中该合约无持仓、无未完成委托，可以标记已核对'
    return {
        'connected': connected,
        'identity': broker.get('identity'),
        'same_account': same_account,
        'clear': clear,
        'symbol': symbol,
        'positions': positions,
        'orders': orders,
        'updated_at': broker.get('updated_at'),
        'message': message,
    }


# 核对当前账户并追加处理说明，保留原错误，不恢复旧交易任务。
def review(task_id, confirmed, note):
    """核对只追加处理说明，保留原错误和原运行状态，绝不恢复旧交易任务。"""
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        task = store.task(task_id)
        if not task:
            raise RecordError('任务不存在')
        if task['status'] in store.ACTIVE:
            raise RecordError('运行中的任务不能标记处理完成')
        if not confirmed:
            raise RecordError('请明确确认已核对账户委托和持仓')
        check = account_check(task)
        if not check['clear']:
            raise RecordError(check['message'])
        from .ledger import release_task_claim

        try:
            release_task_claim(task_id, check.get('identity'))
        except ValueError:
            raise RecordError('账户身份与原交易账本不匹配，无法释放') from None
        db.execute(
            "INSERT INTO task_records(task_id,reviewed_at,review_note) VALUES(?,?,?) ON CONFLICT(task_id) DO UPDATE SET reviewed_at=excluded.reviewed_at,review_note=excluded.review_note",
            (task_id, time.time(), note.strip()),
        )
        db.execute(
            'INSERT INTO events(task_id,created,message) VALUES(?,?,?)',
            (task_id, time.time(), '已核对处理；保留原始错误记录。' + note.strip()),
        )


# 在当前、归档和回收站之间移动已结束任务，保留来源位置便于恢复。
def move(task_id, action):
    """所有移动都可恢复，活动任务和未经核对的异常任务不能被移出当前列表。"""
    if action not in ('archive', 'trash', 'restore'):
        raise RecordError('不支持的记录操作')
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        task = store.task(task_id)
        if not task:
            raise RecordError('任务不存在')
        if task['status'] in store.ACTIVE:
            raise RecordError('请先停止任务，再整理记录')
        if (
            action != 'restore'
            and task['status'] in ('needs_attention', 'interrupted')
            and not task['reviewed_at']
        ):
            raise RecordError('请先打开详情，核对并处理异常，再归档或移入回收站')
        current = task['location']
        previous = task['previous_location']
        if action == 'archive':
            if current == 'trash':
                raise RecordError('请先从回收站恢复')
            target = 'archived'
        elif action == 'trash':
            target = 'trash'
        else:
            target = previous if current == 'trash' and previous == 'archived' else 'active'
        if current == target:
            return
        previous = current if target == 'trash' else 'active'
        db.execute(
            "INSERT INTO task_records(task_id,location,previous_location) VALUES(?,?,?) ON CONFLICT(task_id) DO UPDATE SET location=excluded.location,previous_location=excluded.previous_location",
            (task_id, target, previous),
        )
        db.execute(
            'INSERT INTO events(task_id,created,message) VALUES(?,?,?)',
            (
                task_id,
                time.time(),
                {'archived': '记录已归档', 'trash': '记录已移入回收站', 'active': '记录已恢复到当前列表'}[
                    target
                ],
            ),
        )


# 仅在明确确认后清除回收站记录，限定结果目录且不递归删除未知文件。
def purge(task_id, confirmation):
    """永久删除仅针对已进回收站的记录；路径限定为本项目生成的任务目录。"""
    if confirmation != '永久删除':
        raise RecordError('请输入“永久删除”确认清除平台记录')
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        task = store.task(task_id)
        if not task:
            raise RecordError('任务不存在')
        if task['status'] in store.ACTIVE or task['location'] != 'trash':
            raise RecordError('仅能永久删除回收站内已结束的记录')
        if not re.fullmatch('[a-f0-9]{16}', task_id):
            raise RecordError('任务目录标识无效，未删除文件')
        root = RUNS.resolve()
        folder = (root / task_id).resolve()
        if folder.parent != root or folder.name != task_id:
            raise RecordError('任务目录不在允许范围，未删除文件')
        # 只删除程序已知的结果副本；不递归删除、不跟随目录链接清除未知文件。
        if folder.exists():
            for name in ('result.json', 'result.tmp', 'strategy.py', 'terminal-recovery.json'):
                (folder / name).unlink(missing_ok=True)
            if not any(folder.iterdir()):
                folder.rmdir()
        db.execute('DELETE FROM events WHERE task_id=?', (task_id,))
        db.execute('DELETE FROM task_records WHERE task_id=?', (task_id,))
        db.execute('DELETE FROM tasks WHERE id=?', (task_id,))
