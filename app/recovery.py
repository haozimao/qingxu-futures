"""已结束任务的持仓处理。分别核对独立平仓和已授权的内置策略恢复。"""

import hashlib
import hmac
import time
import uuid
from importlib.metadata import version

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict

from . import VERSION, records, registry, resume, risk, runtime_health, store
from .adapters.tqsdk.compatibility import SDK_VERSION

SOURCE = '"""已确认的原任务持仓平仓，仅创建托管会话，退出由平台只平控制器完成。"""\nSYMBOL = ""\nif not SYMBOL:\n    raise ValueError("仅允许平台确认后运行")\nfrom tqsdk import TqApi\napi = TqApi()\n'


class Confirm(BaseModel):
    model_config = ConfigDict(extra='forbid')
    token: str = ''
    text: str = ''


def require(ok, message):
    if not ok:
        raise HTTPException(409, message)


def prepare(tid, body, secret, resuming=False, automatic=False):
    task = store.task(tid)
    require(
        task
        and task['kind'] in ('simulation', 'live')
        and task['status'] in ('stopped', 'needs_attention', 'interrupted', 'failed')
        and not task.get('reviewed_at'),
        '仅可处理已结束且未核销的交易任务',
    )
    kind = task['kind']
    live = kind == 'live'
    require(
        not runtime_health.halt_path('live_broker' if live else 'broker').exists(),
        '账户已熔断，请先核对持仓和挂单',
    )
    check = records.account_check(task)
    symbol = check['symbol']
    require(
        check['connected']
        and check['same_account']
        and check.get('identity')
        and task['config'].get('identity') == check['identity']
        and symbol == task['config']['symbol']
        and not symbol.startswith('KQ.'),
        '请先连接原账户并核对实际合约',
    )
    require(
        len(check['positions']) == 1 and not check['orders'],
        '需持有单向仓位且无该合约挂单，请在交易客户端核对',
    )
    p = check['positions'][0]
    net = p['pos_long'] - p['pos_short']
    require(
        net
        and not min(p['pos_long'], p['pos_short'])
        and net == task['result'].get('position', {}).get('net'),
        '实际持仓与原任务不符，禁止自动处理',
    )
    rules = risk.validate(store.meta('risk_' + kind, {}))
    profile = store.meta('live_profile', {}) if live else {}
    key = profile.get('key', '')
    if live:
        require(
            key
            and rules['enabled']
            and profile.get('identity') == check['identity']
            and store.meta('live_broker', {}).get('account_key') == key,
            '实盘配置或风控未核对',
        )
    label = '实盘' if live else '模拟'
    text = f"{label} {symbol} {'卖平' if net > 0 else '买平'} {abs(net)}手"
    stamp = body.token.partition('.')[0] if body.token else str(int(time.time()))
    order = dict(parent=tid, kind=kind, symbol=symbol, net=net, stamp=stamp)
    if resuming:
        require(resume.valid(task, rules, key), '恢复条件不符，请核对断点、原进程、策略、风控和持仓归属')
        order.update(
            checkpoint=task['result']['checkpoint'],
            strategy=task['config']['strategy_id'],
            automatic=automatic,
        )
        text = f"{label} {symbol} 恢复{'多' if net > 0 else '空'}仓 {abs(net)}手"
    signature = hmac.new(
        secret, store.dump([order, check['identity'], key, rules]).encode(), 'sha256'
    ).hexdigest()
    token = stamp + '.' + signature
    if not body.token:
        return dict(token=token, text=text, account=profile.get('account_mask', label), symbol=symbol)
    require(
        hmac.compare_digest(token.encode(), body.token.encode())
        and body.text == text
        and 0 <= time.time() - int(stamp) < 90,
        '确认已过期或账户、数量、风控有变，请重新预览',
    )
    if resuming:
        config = dict(task['config'], resume_from=order, auto_resume='off')
        config['config_sha256'] = resume.digest(config)
    else:
        config = exit_config(kind, symbol, key, check, rules, order)
    require(config['sdk_version'] == SDK_VERSION == version('tqsdk'), 'SDK 版本未验证')
    return enqueue(tid, kind, symbol, signature, config, resuming, automatic)


def exit_config(kind, symbol, key, check, rules, order):
    live = kind == 'live'
    binding = registry.binding_report(SOURCE, {}, symbol, 'official')
    config = dict(
        name='独立平仓 · ' + symbol,
        plugin='recovery_exit',
        symbol=symbol,
        params={},
        bar_seconds=60,
        snapshot=dict(
            source=SOURCE, spec=dict(registry.inspect_source(SOURCE), revision=registry.revision(SOURCE))
        ),
        app_version=VERSION,
        sdk_version=version('tqsdk'),
        account_key=key,
        identity=check['identity'],
        split_mode='official',
        binding=binding,
        binding_confirmation=binding['digest'],
        exit_order=order,
        live_confirmation='实盘交易' if live else '',
        kind=kind,
        confirmed=dict(
            binding=binding,
            account=key,
            bar=60,
            risk=rules,
            source=hashlib.sha256(SOURCE.encode()).hexdigest(),
            params={},
            symbol=symbol,
        ),
    )
    return config


def enqueue(tid, kind, symbol, signature, config, resuming, automatic):
    new_id = uuid.uuid4().hex[:16]
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        require(
            not db.execute(
                "SELECT 1 FROM tasks WHERE kind=? AND json_extract(config,'$.symbol')=? AND status IN ('queued','starting','running','stopping')",
                (kind, symbol),
            ).fetchone(),
            '该合约仍有活动任务',
        )
        require(
            db.execute(
                'INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)', ('exit:' + signature, store.dump(new_id))
            ).rowcount,
            '该确认已使用',
        )
        db.execute(
            "INSERT INTO tasks(id,kind,status,config,created,updated) VALUES(?,?,?,?,?,?)",
            (new_id, kind, 'queued', store.dump(config), time.time(), time.time()),
        )
    if resuming:
        store.event(tid, '已创建恢复任务 ' + new_id)
        store.event(new_id, ('自动' if automatic else '手动') + '恢复自 ' + tid + '，等待会话复核')
    return dict(id=new_id)


def take_claim(book, task, order):
    """在账户锁内校验旧任务的已确认持仓及未决意图，再原子移交新任务。"""
    scope = (book.kind, book.account_key, order['symbol'])
    with book.order_lock(), book.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        changed = db.execute(
            "UPDATE risk_claims SET task_id=? WHERE kind=? AND account_key=? AND symbol=? AND task_id=? AND gross=? AND pending='[]'",
            (task, *scope, order['parent'], abs(order['net'])),
        )
        if not changed.rowcount:
            raise RuntimeError('原任务持仓占用或未确认委托有变，禁止平仓')
        db.execute(
            'UPDATE pending_sync SET task_id=? WHERE kind=? AND account_key=? AND symbol=? AND task_id=?',
            (task, *scope, order['parent']),
        )
        if 'checkpoint' in order:
            resume.transfer(db, book, scope, task, order)
        book._history(
            db,
            task,
            order['symbol'],
            'RESUME_CONFIRMED' if 'checkpoint' in order else 'EXIT_CONFIRMED',
            order,
        )


def check_exit(runtime, position):
    order = runtime.config.get('exit_order') or runtime.config['resume_from']
    if not (
        order['kind'] == runtime.kind
        and order['symbol'] == runtime.symbol
        and 0 <= time.time() - int(order['stamp']) < 90
        and position['net'] == order['net']
        and not (position['long'] and position['short'])
    ):
        raise RuntimeError('平仓确认失效或持仓发生变化，请重新核对')


def restart_ids():
    return [
        row['id']
        for row in store.rows("""SELECT id FROM tasks WHERE status='running' AND command=''
        AND json_extract(config,'$.auto_resume') IN ('restart','both')""")
    ]


def crashed(task):
    return (
        task['status'] == 'running'
        and not task.get('command')
        and task['config'].get('auto_resume') in ('crash', 'both')
    )


def attempt(tid):
    """仅消费监督者记录的一次性意图。等待原账户主动就绪，不发起连接。"""
    from . import server

    with server.trading_lock:
        task = store.task(tid)
        if not task:
            return True
        cp = task['result'].get('checkpoint') or {}
        try:
            require(
                task['config'].get('auto_resume', 'off') != 'off'
                and 0 <= time.time() - cp.get('stamp', 0) < 600
                and task['command'] != 'flatten',
                '断点缺失或已超过十分钟',
            )
            broker = store.meta('live_broker' if task['kind'] == 'live' else 'broker', {})
            if broker.get('state') != 'connected' or not server.manager_healthy():
                return False
            preview = prepare(tid, Confirm(), server.PREVIEW_KEY, True, True)
            prepare(
                tid, Confirm(token=preview['token'], text=preview['text']), server.PREVIEW_KEY, True, True
            )
        except HTTPException as exc:
            store.event(tid, '自动恢复已停止 · ' + str(exc.detail))
        return True
