"""实盘验收只读报告。仅使用本地快照与独立账本，不读取密码、不创建 SDK 会话或授权交易。"""

import hashlib
import json
import math
import sqlite3
import time
from contextlib import closing, nullcontext
from datetime import date
from types import SimpleNamespace

import psutil

from . import VERSION, acceptance, faults, ledger, reconciliation, risk, runtime_health, store
from .adapters.tqsdk.capabilities import require_production
from .adapters.tqsdk.compatibility import SDK_VERSION

MANUAL = [
    '向期货公司确认程序化交易报告已获确认，核对天勤接入、AppID 和品种权限。',
    '核对交易客户端的资金、今昨仓、活动委托及成交，确认目标合约报价持续更新。',
    '复核实际合约、乘数、开仓下限、限额、策略源码和止损。首轮关闭自动恢复。',
    '隔离演练部分成交、撤余、断线重连与持仓恢复，核对无重复委托，区分保仓停止与平仓停止。',
    '确认备用交易客户端可用，核实紧急停止和人工接管步骤，另机验证失联告警到达。',
    '核对夜盘、跨周、持续负载与停止耗时。真实报撤单、开平和结算需另行授权验收。',
]


def daily(db, identity):
    """只比较同一账户同一天最新基线，两种核对分别展示，禁止手工记录覆盖文件差异。"""
    rows = db.execute(
        """SELECT day,summary FROM settlements WHERE kind='live' AND account_key=?
        ORDER BY day DESC LIMIT 30""",
        (identity,),
    ).fetchall()
    last = {}
    for kind, text in db.execute(
        """SELECT event_type,data FROM audit WHERE kind='live' AND account_key=?
            AND event_type IN ('DAY_CHECK','FILE_CHECK') ORDER BY seq DESC""",
        (identity,),
    ):
        value = json.loads(text)
        last.setdefault((value['day'], kind), value)
    out = []
    for day, text in rows:
        observed = json.loads(text)['observed']
        row = dict(day=date.fromisoformat(day).isoformat())
        for name, event in [('manual', 'DAY_CHECK'), ('file', 'FILE_CHECK')]:
            item = last.get((day, event))
            if not item:
                row[name] = 'missing'
            elif item['observed'] != observed or (
                name == 'file' and item.get('observation_sha256') != hashlib.sha256(text.encode()).hexdigest()
            ):
                row[name] = 'stale'
            else:
                ok = acceptance.matched(item.get('differences'))
                row[name] = (
                    'matched' if ok and (name == 'manual' or item.get('issue_count') == 0) else 'difference'
                )
        out.append(row)
    return out


def simulation(db):
    snap = store.meta('broker', {})
    if (
        not snap.get('identity')
        or snap.get('state') != 'connected'
        or not acceptance.recent(snap, time.time())
    ):
        return None
    book = SimpleNamespace(account_key=snap['identity'], connect=lambda: nullcontext(db))
    evidence = acceptance.report(book, snap)
    days = evidence['days']
    return dict(
        days=len(days),
        continuity=evidence['continuity'],
        gaps=sum(v['gaps'] for v in days.values()),
        checked=sum(v['checked'] for v in days.values()),
        flags=evidence['flags'],
    )


def worker_matches(proc, pid):
    """Windows 虚拟环境可由启动器持有句柄，心跳来自其直属 Python 子进程。"""
    if type(pid) is not int or pid <= 0:
        return False
    if pid == proc.pid:
        return True
    try:
        child = psutil.Process(pid)
        return child.ppid() == proc.pid and child.is_running() and proc.poll() is None
    except psutil.Error:
        return False


def observer_alive(manager):
    proc = getattr(manager, 'live_broker', None)
    progress = runtime_health.read('live_broker')
    return bool(
        proc
        and proc.poll() is None
        and acceptance.recent(progress, time.time())
        and progress.get('instance')
        and progress['instance'] == manager.worker_ids.get('broker-live')
        and worker_matches(proc, progress.get('pid'))
        and not progress.get('halted')
        and type(progress.get('blocked_seconds')) in (int, float)
        and type(progress.get('budget_seconds')) in (int, float)
        and 0 <= progress['blocked_seconds'] <= progress['budget_seconds']
    )


def report(credentials, live_file, healthy, manager):
    """汇总检查只对生成时刻有效。未知信息保留缺口，不推断无持仓或已获柜台许可。"""
    snap = store.meta('live_broker', {})
    now = time.time()
    profile = store.meta('live_profile', {})
    identity = profile.get('identity')
    configured = bool(credentials and live_file and profile.get('key') and identity)
    checks = []

    def check(code, title, ok, detail):
        checks.append(
            dict(
                code=code,
                title=title,
                status='unknown' if ok is None else 'ok' if ok else 'attention',
                detail=detail,
            )
        )

    try:
        require_production()
        production = True
    except RuntimeError:
        production = False
    check(
        'environment',
        '生产环境与 SDK',
        production and acceptance.SDK == SDK_VERSION,
        '采集模式应为生产环境，SDK 应为 ' + SDK_VERSION,
    )
    check('profile', '账户配置', configured, '仅检查快期和实盘配置是否存在，登录时仍需核验密文与身份。')
    check(
        'supervisor',
        '监督与账户熔断',
        healthy and not runtime_health.halt_path('live_broker').exists(),
        '在系统诊断中检查监督进度和账户熔断。',
    )
    waiting = set(getattr(manager, 'resumes', ()))
    active = store.active_count('live')
    pending = (
        sum(r['id'] in waiting for r in store.rows("SELECT id FROM tasks WHERE kind='live'"))
        if waiting
        else 0
    )
    check(
        'tasks',
        '活动与自动恢复',
        not active and not pending,
        f'实盘活动任务 {active} 个，等待自动恢复 {pending} 个。连接就绪可能触发恢复。',
    )
    history = store.rows(
        """SELECT count(*) AS unresolved,
        count(json_extract(t.config,'$.resume_from')) AS resumed
        FROM tasks t LEFT JOIN task_records r ON t.id=r.task_id
        WHERE t.kind='live' AND json_extract(t.config,'$.identity')=?
        AND t.status IN ('interrupted','needs_attention','failed') AND COALESCE(r.reviewed_at,0)=0""",
        (identity,),
    )[0]
    check(
        'recovery',
        '中断与恢复复核',
        not history['unresolved'] if configured else None,
        f"本账户仍有 {history['unresolved']} 个异常任务未核销，其中 {history['resumed']} 个来自恢复。请先核对原委托和仓位。"
        if configured
        else '等待配置后按身份核对历史任务。',
    )
    try:
        rules = risk.validate(store.meta('risk_live', {}))
        check(
            'risk',
            '实盘开仓风控',
            rules['enabled'] and not rules['pause_opening'],
            f"风控{'已启用' if rules['enabled'] else '未启用，禁止实盘开仓'}，暂停开仓{'开' if rules['pause_opening'] else '关'}。单合约 {rules['max_contract_lots']} 手，账户 {rules['max_total_lots']} 手，保证金比例上限 {rules['max_margin_ratio']:.1%}。",
        )
        check(
            'loss',
            '亏损保护',
            bool(rules['max_trading_loss'] and rules['max_strategy_loss']),
            f"交易日 {rules['max_trading_loss']} 元，单策略 {rules['max_strategy_loss']} 元。0 表示该项未启用，额度由本人核定。",
        )
    except (TypeError, ValueError, AttributeError):
        check('risk', '实盘开仓风控', False, '风控参数无效，请在系统诊断中核对。')
    code = (snap.get('fault') or {}).get('code')
    reason = ' · '.join(faults.CATALOG.get(code, ('等待原实盘账户连接', '请先核对自动恢复与柜台权限')))
    connected = snap.get('state') == 'connected'
    check(
        'connection', '账户观察连接', connected, '已收到连接状态，仍需核对下列数据。' if connected else reason
    )
    match = bool(
        configured
        and snap.get('account_type') == 'TqAccount'
        and snap.get('identity') == identity
        and snap.get('account_key') == profile['key']
    )
    check('identity', '身份与配置版本', match if connected else None, '必须与当前实盘配置一致。')
    fresh = acceptance.recent(snap, now)
    check('fresh', '快照时效', fresh if connected else None, '仅采用最近 10 秒内的快照，未来时间也视为异常。')
    links = snap.get('connections') or {}
    linked = links.get('market') is True and links.get('trade') is True
    alive = observer_alive(manager)
    check(
        'observer',
        '实盘观察进程',
        alive if connected else None,
        '核对观察进程身份、心跳和运行超时，已退出进程的快照不能用于验收。',
    )
    trusted = connected and match and fresh and alive
    check(
        'links',
        '行情与交易链路',
        linked if trusted else None,
        (
            '行情'
            + ('正常' if links.get('market') else '异常')
            + '，交易'
            + ('正常' if links.get('trade') else '异常')
        )
        if trusted
        else '等待可信账户快照。',
    )
    usable = trusted and linked
    funds = snap.get('account') or {}
    complete = all(
        type(funds.get(k)) in (float, int) and math.isfinite(funds[k])
        for k in ('balance', 'available', 'margin', 'commission')
    )
    check(
        'funds',
        '资金字段',
        complete if usable else None,
        '检查权益、可用、保证金和手续费是否有数值，金额仍须对照柜台。',
    )
    details = all(isinstance(snap.get(k), list) for k in ('positions', 'orders', 'trades'))
    exposure = None
    if (
        usable
        and details
        and all(isinstance(o, dict) and o.get('status') in ('ALIVE', 'FINISHED') for o in snap['orders'])
    ):
        exposure = dict(
            positions=len(snap['positions']),
            orders=sum(o.get('status') == 'ALIVE' for o in snap['orders']),
            trades=len(snap['trades']),
        )
    check(
        'exposure',
        '持仓与挂单',
        not (exposure['positions'] or exposure['orders']) if exposure else None,
        '核实已有持仓和挂单的归属，不自动处理。' if exposure else '未取得完整可信的持仓、委托及成交列表。',
    )
    days = []
    sim = None
    aligned = None
    audit_ok = None
    try:
        with closing(
            sqlite3.connect(
                (ledger.DATA / 'audit.sqlite3').resolve().as_uri() + '?mode=ro', uri=True, timeout=0.15
            )
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN')
            sim = simulation(db)
            if configured:
                days = daily(db, identity)
                pending_sync = db.execute(
                    "SELECT 1 FROM pending_sync WHERE kind='live' AND account_key=? LIMIT 1", (identity,)
                ).fetchone()
                audit_ok = not pending_sync
                if exposure:
                    state = snap.get('reconciliation', {})
                    book = SimpleNamespace(
                        kind='live',
                        account_key=identity,
                        trading_day=state.get('day'),
                        connect=lambda: nullcontext(db),
                    )
                    diff = reconciliation.compare(book, snap)
                    aligned = bool(
                        not pending_sync
                        and state.get('day')
                        and state.get('halted') is False
                        and not any(diff.values())
                        and all(state.get(k) == [] for k in diff)
                    )
    except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        days = []
        sim = None
        audit_ok = False
        aligned = None
    check(
        'audit',
        '独立账本与待同步委托',
        audit_ok,
        '账本缺失、读取异常或有待同步记录时，请查系统诊断和交易客户端。',
    )
    check(
        'alignment',
        '策略与柜台一致性',
        aligned,
        '比较持仓明细、委托、成交和外部操作，并检查交易日与亏损熔断。',
    )
    check(
        'daily',
        '近期日终核对',
        all(
            'matched' in (d['file'], d['manual'])
            and 'difference' not in (d['file'], d['manual'])
            and 'stale' not in (d['file'], d['manual'])
            for d in days
        )
        if days
        else None,
        '按最近 30 个已观察交易日汇总。基线变化须重核，缺失字段不能当作零差异。',
    )
    check(
        'simulation',
        '本版模拟观察',
        not sim['flags'] if sim else None,
        '按当前连接的模拟账户统计。建议至少 10 个交易日，逐日核对中断和差异。',
    )
    return dict(
        version=VERSION,
        sdk=acceptance.SDK,
        generated_at=now,
        observed_at=snap.get('updated_at') if trusted else None,
        checks=checks,
        days=days,
        simulation=sim,
        exposure=exposure,
        manual=MANUAL,
        manual_review_required=True,
    )
