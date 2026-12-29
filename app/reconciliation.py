"""只读账户与独立风险账本的核对，人工移仓仅记录计划。"""

import json
import time

from . import futures, risk, store
from .acceptance import Observation, recent
from .ledger import Ledger, trade_details
from .statement_check import projection

SIDES = {
    'long': 'pos_long',
    'short': 'pos_short',
    'today': 'pos_long_today',
    'history': 'pos_long_his',
    'short_today': 'pos_short_today',
    'short_history': 'pos_short_his',
}


def compare_details(detail, claim, position, active, trades, day):
    """比较独立会话的快照，单独记录缺失字段。"""
    issues = []
    unknown = set()

    def check(field, a, b, **ref):
        if a is None or b is None:
            unknown.add(field)
        if a != b:
            issues.append(dict(field=field, expected=a, actual=b, **ref))

    expected = detail.get('state', {}).get('position')
    if expected is None:
        unknown.add("position")
    else:
        for name, key in SIDES.items():
            check(name, expected.get(name), position.get(key))
    for order in json.loads(claim['pending']):
        oid = order['order_id']
        if oid in active:
            for field in ('direction', 'offset'):
                check(field, order.get(field), active[oid].get(field), order_id=oid)
    if not day or detail.get('day') != day:
        unknown.add("day")
    else:
        seen = trade_details(trades, claim['task_id'])
        recorded = detail['fills']
        for key in sorted(seen.keys() | recorded.keys()):
            oid, tid, _ = json.loads(key)
            left, right = recorded.get(key, {}), seen.get(key, {})
            for field in ('direction', 'offset', 'price', 'volume', 'commission'):
                check(field, left.get(field), right.get(field), order_id=oid, trade_id=tid)
    return issues, sorted(unknown)


def compare(book, snapshot):
    def symbol(row):
        return row['exchange_id'] + '.' + row['instrument_id']

    positions = {symbol(p): p for p in snapshot['positions']}
    active = {o['order_id']: o for o in snapshot['orders'] if o['status'] == 'ALIVE'}
    key = (book.kind, book.account_key)
    with book.connect() as db:
        pending = {
            r[0] for r in db.execute('SELECT symbol FROM pending_sync WHERE kind=? AND account_key=?', key)
        }
        claims = db.execute(
            'SELECT * FROM risk_claims LEFT JOIN claim_details USING(kind,account_key,task_id) WHERE kind=? AND account_key=?',
            key,
        ).fetchall()
    rows = []
    incomplete = []
    for claim in claims:
        name = claim['symbol']
        position = positions.pop(name, dict.fromkeys(SIDES.values(), 0))
        actual = position['pos_long'] + position['pos_short']
        issues, unknown = compare_details(
            json.loads(claim['details'] or '{}'),
            claim,
            position,
            active,
            snapshot.get('trades', []),
            getattr(book, 'trading_day', None),
        )
        if unknown:
            incomplete.append(dict(symbol=name, fields=unknown))
        expected = {o['order_id']: o['volume_left'] for o in json.loads(claim['pending'])}
        seen = {oid: o['volume_left'] for oid, o in active.items() if symbol(o) == name}
        if issues or expected != seen or actual != claim['gross'] or name in pending:
            rows.append(
                dict(
                    symbol=name,
                    details=issues,
                    task=claim['task_id'],
                    gross=claim['gross'],
                    actual=actual,
                    orders=len(seen),
                    missing=sorted(expected.keys() - seen.keys()),
                    unexpected=sorted(seen.keys() - expected.keys()),
                    changed=[
                        dict(order_id=oid, expected=expected[oid], actual=seen[oid])
                        for oid in sorted(expected.keys() & seen.keys())
                        if expected[oid] != seen[oid]
                    ],
                    pending=name in pending,
                )
            )
    external = set(positions) | {symbol(o) for o in active.values()} - {c['symbol'] for c in claims}
    return dict(differences=rows, incomplete=incomplete, external=sorted(external))


FUNDS = ('pre_balance', 'deposit', 'withdraw', 'margin', 'frozen_margin', 'available')


class Observer:
    def __init__(self, gateway, kind, publish=None):
        self.publish = publish
        self.book = Ledger(kind, gateway.identity)
        self.gate = risk.RiskGate({}, self.book)
        self.api = gateway.api
        self.year = None
        self.last = None
        self.since = {}
        self.persistent = set()
        self.last_seen = None
        self.observation = Observation()

    def update(self, snapshot):
        year = futures.datetime.now(futures.SH).year
        if year != self.year:
            self.calendar = futures.calendar_window(self.api.get_trading_calendar, year)
            # 复用本次观察已经取得的 SDK 日历，研究查询无需建立账户连接。
            if self.book.kind == 'simulation' and self.publish and self.calendar is not None:
                self.publish(
                    f'simulation_calendar:{year}',
                    {
                        day.date().isoformat(): bool(trading)
                        for day, trading in zip(self.calendar.date, self.calendar.trading)
                    },
                )
            self.year = year
        day = futures.trading_day(self.calendar)
        self.book.trading_day = day
        self.gate.config = risk.validate(store.meta('risk_' + self.book.kind, {}))
        self.gate.observe_account(snapshot)
        diff = compare(self.book, snapshot)
        now = time.monotonic()
        if self.last_seen is not None and now - self.last_seen > 10:
            self.since.clear()
        self.last_seen = now
        self.since = {
            (r['task'], r['symbol']): self.since.get((r['task'], r['symbol']), now)
            for r in diff['differences']
        }
        for r in diff['differences']:
            r['seconds'] = int(now - self.since[r['task'], r['symbol']])
            r['stage'] = 'persistent' if r['seconds'] >= 30 else 'observing'
            key = (r['task'], r['symbol'])
            if r['stage'] == 'persistent' and key not in self.persistent:
                self.book.append('DIFF_OPEN', r, task_id=key[0], symbol=key[1])
                self.persistent.add(key)
        for task, symbol in self.persistent - self.since.keys():
            self.book.append('DIFF_END', dict(task=task, symbol=symbol), task_id=task, symbol=symbol)
            self.persistent.remove((task, symbol))
        account = snapshot['account']
        totals = dict(
            **{name: account.get(name) for name in FUNDS},
            balance=account['balance'],
            commission=account.get('commission'),
            volume=sum(t['volume'] for t in snapshot['trades']),
            gross=sum(p['pos_long'] + p['pos_short'] for p in snapshot['positions']),
        )
        # 休市空档不覆盖最后一次可信观察。
        detail = projection(snapshot)
        if day and (day, totals, detail) != self.last:
            with self.book.connect() as db:
                db.execute(
                    'INSERT OR REPLACE INTO settlements VALUES(?,?,?,?)',
                    (
                        self.book.kind,
                        self.book.account_key,
                        day,
                        json.dumps(dict(totals, observed=time.time(), detail=detail)),
                    ),
                )
            self.last = day, totals, detail
        if self.book.kind == "simulation" and day:
            self.observation.record(self.book, day, diff, time.time())
        return dict(diff, day=day, flow=self.book.flow(day), totals=totals, halted=self.gate.loss_halted)


def current(kind):
    if kind not in ('simulation', 'live'):
        raise ValueError('账户类型错误')
    snap = store.meta('broker' if kind == 'simulation' else 'live_broker', {})
    if snap.get('state') != 'connected' or not recent(snap, time.time()) or not snap.get('identity'):
        raise ValueError('请先连接并等待最新账户快照')
    return Ledger(kind, snap['identity']), snap


def history(kind):
    book, snap = current(kind)
    with book.connect() as db:
        key = (kind, book.account_key)
        days = db.execute(
            'SELECT day,summary FROM settlements WHERE kind=? AND account_key=? ORDER BY day DESC LIMIT 30',
            key,
        ).fetchall()
        events = db.execute(
            "SELECT created,event_type,data FROM audit WHERE kind=? AND account_key=? AND event_type IN ('ROLL_PLAN','DAY_CHECK','FILE_CHECK','DIFF_OPEN','DIFF_END','DIFF_REVIEW') ORDER BY seq DESC LIMIT 20",
            key,
        ).fetchall()
    return dict(
        identity=book.account_key,
        report=snap.get('reconciliation'),
        days={d: {k: v for k, v in json.loads(s).items() if k != 'detail'} for d, s in days},
        events=[dict(time=t, type=k, data=json.loads(v)) for t, k, v in events],
    )


def record(kind, body):
    book, snap = current(kind)
    if body.identity != book.account_key:
        raise ValueError('账户已发生变化')
    if body.review_task:
        rows = snap.get('reconciliation', {}).get('differences', [])
        row = next(
            (
                r
                for r in rows
                if r['task'] == body.review_task and r['symbol'] == body.symbol and r['stage'] == 'persistent'
            ),
            None,
        )
        if not row or not body.note.strip():
            raise ValueError('请确认最新持续差异并填写处置依据')
        result = dict(
            task=body.review_task,
            symbol=body.symbol,
            note=body.note.strip(),
            actor='本机管理员',
            snapshot=row,
        )
        book.append('DIFF_REVIEW', result, task_id=body.review_task, symbol=body.symbol)
        return result
    if body.target:
        old, new = body.symbol, body.target
        import re

        if not old or old == new or re.sub(r'[0-9]+$', '', old) != re.sub(r'[0-9]+$', '', new):
            raise ValueError('请选择同品种不同月份的实际合约')
        records = store.meta('contracts', {}).get('records', [])
        if not any(r['instrument_id'] == new and not r['expired'] for r in records):
            raise ValueError('目标合约未核实')
        exposed = any(
            p['exchange_id'] + '.' + p['instrument_id'] == old
            for p in snap['positions'] + [o for o in snap['orders'] if o['status'] == 'ALIVE']
        )
        result = dict(symbol=old, target=new, remaining=exposed)
        book.append('ROLL_PLAN', result, symbol=old)
        return result
    with book.connect() as db:
        row = db.execute(
            'SELECT summary FROM settlements WHERE kind=? AND account_key=? AND day=?',
            (kind, body.identity, body.day),
        ).fetchone()
    if not row:
        raise ValueError('没有该日账户观察数据')
    base = json.loads(row[0])
    base.pop('detail', None)
    diffs = {}
    for name in ('balance', 'commission', 'volume', 'gross', *FUNDS):
        value = getattr(body, name)
        if value is None and name in FUNDS:
            continue
        if value is None:
            raise ValueError('请填写完整结算数据')
        diffs[name] = None if base.get(name) is None else round(value - base[name], 2)
    result = dict(
        day=body.day,
        differences=diffs,
        observed=base['observed'],
        baseline=base,
        statement={name: getattr(body, name) for name in diffs},
    )
    book.append('DAY_CHECK', result)
    return result
