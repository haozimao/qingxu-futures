"""独立追加交易审计库：先记录委托意图再发送，任务删除不会删除审计。"""

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager

from . import observability as obs
from .paths import DATA


def trade_details(trades, task):
    """只保留可按委托、成交编号和时间关联的本任务成交字段。"""
    return {
        json.dumps([t['order_id'], t.get('trade_id'), t.get('trade_date_time')]): {
            k: t.get(k) for k in ('volume', 'price', 'direction', 'offset', 'commission')
        }
        for t in trades
        if t.get('order_id', '').startswith('QT_' + task + '_')
    }


class AuditUnavailable(RuntimeError):
    pass


class Ledger:
    def __init__(self, kind, account_key):
        self.kind = kind
        self.account_key = account_key
        self.cache = {}
        self.positions = {}
        self.path = DATA / 'audit.sqlite3'
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY AUTOINCREMENT,event_key TEXT UNIQUE,created REAL,kind TEXT,account_key TEXT,task_id TEXT,order_id TEXT,symbol TEXT,event_type TEXT,data TEXT);
            CREATE INDEX IF NOT EXISTS audit_task ON audit(task_id,seq);
            CREATE TABLE IF NOT EXISTS risk_days(kind TEXT,account_key TEXT,day TEXT,baseline REAL,halted INTEGER DEFAULT 0,PRIMARY KEY(kind,account_key,day));''')
            db.execute(
                'CREATE TABLE IF NOT EXISTS risk_claims(kind TEXT,account_key TEXT,symbol TEXT,task_id TEXT,gross INTEGER,pending TEXT,price REAL,multiple REAL,updated REAL,PRIMARY KEY(kind,account_key,symbol))'
            )
            db.executescript('''
            CREATE TABLE IF NOT EXISTS claim_details(kind TEXT,account_key TEXT,task_id TEXT,details TEXT,PRIMARY KEY(kind,account_key,task_id));
            CREATE TABLE IF NOT EXISTS strategy_owner(kind TEXT,account_key TEXT,task_id TEXT,strategy TEXT,PRIMARY KEY(kind,account_key,task_id));
            CREATE TABLE IF NOT EXISTS day_fills(kind TEXT,account_key TEXT,day TEXT,exchange_id TEXT,order_id TEXT,trade_id TEXT,volume INTEGER NOT NULL,PRIMARY KEY(kind,account_key,day,exchange_id,order_id,trade_id));
            CREATE TABLE IF NOT EXISTS pending_sync(kind TEXT,account_key TEXT,task_id TEXT,symbol TEXT,PRIMARY KEY(kind,account_key,task_id));
            CREATE TABLE IF NOT EXISTS futures_day(kind TEXT,account_key TEXT,day TEXT,baseline REAL,peak REAL,equity REAL,halt TEXT DEFAULT '',PRIMARY KEY(kind,account_key,day));
            CREATE TABLE IF NOT EXISTS daily_flow(kind TEXT,account_key TEXT,day TEXT,exchange_id TEXT,operation TEXT,count INTEGER,PRIMARY KEY(kind,account_key,day,exchange_id,operation));
            CREATE TABLE IF NOT EXISTS candidate_sessions(account_key TEXT,version TEXT,sdk TEXT,day TEXT,session TEXT,summary TEXT NOT NULL,PRIMARY KEY(account_key,version,sdk,day,session));
            CREATE TABLE IF NOT EXISTS settlements(kind TEXT,account_key TEXT,day TEXT,summary TEXT,PRIMARY KEY(kind,account_key,day));
            ''')
            db.execute('CREATE INDEX IF NOT EXISTS audit_gate ON audit(kind,account_key,event_type,created)')
            db.execute(
                'CREATE TABLE IF NOT EXISTS operation_budget(created REAL,kind TEXT,account_key TEXT,exchange_id TEXT,operation TEXT,task_id TEXT,order_id TEXT)'
            )
            db.execute(
                'CREATE INDEX IF NOT EXISTS operation_window ON operation_budget(kind,account_key,created)'
            )
            db.execute('CREATE INDEX IF NOT EXISTS operation_expiry ON operation_budget(created)')

    @contextmanager
    def order_lock(self):
        """多个原生进程共享有界账户锁；风险检查与意图预留不可相互穿插。"""
        name = hashlib.sha256((self.kind + ':' + self.account_key).encode()).hexdigest()[:24]
        path = self.path.parent / ('order-gate-' + name + '.lock')
        handle = path.open('a+b')
        locked = False
        deadline = time.monotonic() + 0.3
        try:
            handle.seek(0, 2)
            if handle.tell() == 0:
                handle.write(b'0')
                handle.flush()
            while not locked:
                try:
                    handle.seek(0)
                    if os.name == 'nt':
                        import msvcrt

                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                except OSError:
                    if time.monotonic() >= deadline:
                        raise AuditUnavailable('交易账本账户锁等待超时，禁止新增委托') from None
                    time.sleep(0.01)
            yield
        finally:
            if locked:
                handle.seek(0)
                if os.name == 'nt':
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()

    def start_claim(self, task_id, symbol, price, multiple, strategy=None):
        """旧任务有未确认风险时不能靠新建进程清零，须通过账户核对流程处理。"""
        with self.order_lock(), self.connect() as db:
            if db.execute(
                'SELECT 1 FROM pending_sync WHERE kind=? AND account_key=? AND symbol=?',
                (self.kind, self.account_key, symbol),
            ).fetchone():
                raise AuditUnavailable('未完成账户核对，请先处理原任务')
            row = db.execute(
                'SELECT * FROM risk_claims WHERE kind=? AND account_key=? AND symbol=?',
                (self.kind, self.account_key, symbol),
            ).fetchone()
            if row and row['task_id'] != task_id and (row['gross'] or json.loads(row['pending'])):
                raise AuditUnavailable('交易账本保留原任务的持仓或未确认委托，请核对原任务后重新启动')
            self.strategy = strategy or task_id
            db.execute(
                'INSERT OR REPLACE INTO strategy_owner VALUES(?,?,?,?)',
                (self.kind, self.account_key, task_id, self.strategy),
            )
            db.execute(
                'INSERT OR REPLACE INTO risk_claims VALUES(?,?,?,?,?,?,?,?,?)',
                (self.kind, self.account_key, symbol, task_id, 0, '[]', price, multiple, time.time()),
            )

    def _history(self, db, task, symbol, event, data):
        """与风险占用同一事务提交，避免回放与可用额度脱节。"""
        db.execute(
            "INSERT INTO audit(event_key,created,kind,account_key,task_id,order_id,symbol,event_type,data) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                uuid.uuid4().hex,
                time.time(),
                self.kind,
                self.account_key,
                task,
                "",
                symbol,
                event,
                json.dumps(data, allow_nan=False),
            ),
        )

    def claim(
        self, task_id, symbol, gross, pending, price, multiple, *, position=None, trades=(), reason="update"
    ):
        """调用方持有账户锁；确认过的持仓及未完成意图供其他策略保守预留。"""
        with self.connect() as db:
            changed = db.execute(
                'UPDATE risk_claims SET gross=?,pending=?,price=?,multiple=?,updated=? WHERE kind=? AND account_key=? AND symbol=? AND task_id=?',
                (
                    gross,
                    json.dumps(pending, allow_nan=False),
                    price,
                    multiple,
                    time.time(),
                    self.kind,
                    self.account_key,
                    symbol,
                    task_id,
                ),
            )

            if not changed.rowcount:
                raise AuditUnavailable("当前任务没有对应合约的风险登记")
            # 只比较任务进程实际看见的当日回报，不能用观察进程自己的快照充当基准。
            key = (self.kind, self.account_key, task_id)
            fills = trade_details(trades, task_id)
            state = dict(
                gross=gross,
                position=position,
                orders=[
                    {k: o.get(k) for k in ("order_id", "direction", "offset", "volume_left")} for o in pending
                ],
                open_left=sum(o["volume_left"] for o in pending if o.get("offset") == "OPEN"),
                unknown_left=sum(o["volume_left"] for o in pending if not o.get("offset")),
            )
            payload = json.dumps(
                dict(state=state, fills=fills, day=getattr(self, "trading_day", None)),
                sort_keys=True,
                allow_nan=False,
            )
            saved = db.execute(
                "INSERT INTO claim_details VALUES(?,?,?,?) ON CONFLICT DO UPDATE SET details=excluded.details WHERE details<>excluded.details",
                (*key, payload),
            )
            if saved.rowcount:
                self._history(db, task_id, symbol, "RISK_STATE", dict(**state, reason=reason))

    def sync(self, task, symbol, pending):
        with self.connect() as db:
            if pending:
                update = db.execute(
                    'INSERT OR IGNORE INTO pending_sync VALUES(?,?,?,?)',
                    (self.kind, self.account_key, task, symbol),
                )
            else:
                update = db.execute(
                    'DELETE FROM pending_sync WHERE kind=? AND account_key=? AND task_id=?',
                    (self.kind, self.account_key, task),
                )

            if update.rowcount:
                self._history(db, task, symbol, "SYNC_STATE", dict(pending=pending))

    def observe_day(self, day, equity, config):
        key = (self.kind, self.account_key, day)
        with self.connect() as db:
            db.execute(
                'INSERT OR IGNORE INTO futures_day(kind,account_key,day,baseline,peak,equity) VALUES(?,?,?,?,?,?)',
                (*key, equity, equity, equity),
            )
            row = db.execute(
                'SELECT * FROM futures_day WHERE kind=? AND account_key=? AND day=?', key
            ).fetchone()
            peak = max(row['peak'], equity)
            reason = row['halt']
            for name, base in [('max_trading_loss', row['baseline']), ('max_drawdown', peak)]:
                if config[name] and base - equity >= config[name]:
                    reason = reason or name
            db.execute(
                'UPDATE futures_day SET peak=?,equity=?,halt=? WHERE kind=? AND account_key=? AND day=?',
                (peak, equity, reason, *key),
            )
            return reason

    def flow(self, day):
        with self.connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    'SELECT exchange_id,operation,count FROM daily_flow WHERE kind=? AND account_key=? AND day=?',
                    (self.kind, self.account_key, day),
                )
            ]

    def shared_volume(self, trades: list[dict]) -> int:
        """在账户锁内合并本交易日各会话的成交，先保存成交再释放委托预占。"""
        day = getattr(self, "trading_day", None)
        if not day:
            return sum(t['volume'] for t in trades)
        key = (self.kind, self.account_key, day)
        rows = [
            (*key, t.get("exchange_id", ""), t.get("order_id", ""), t["trade_id"], t["volume"])
            for t in trades
            if t.get("trade_id")
        ]
        unknown = sum(t['volume'] for t in trades if not t.get("trade_id"))
        with self.connect() as db:
            db.executemany(
                "INSERT INTO day_fills VALUES (?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET volume=max(volume,excluded.volume)",
                rows,
            )
            total = db.execute(
                "SELECT COALESCE(SUM(volume),0) FROM day_fills WHERE kind=? AND account_key=? AND day=?", key
            ).fetchone()[0]
        return total + unknown

    def risk_snapshot(self, snapshot: dict, rate: float) -> tuple[dict, float]:
        """补足其他进程尚未传到本SDK会话的订单和持仓；各合约使用各自乘数和价格。"""
        result = {
            **snapshot,
            'positions': [dict(p) for p in snapshot.get('positions', [])],
            'orders': [dict(o) for o in snapshot.get('orders', [])],
        }
        orders = {o['order_id']: o for o in result['orders']}
        extra_margin = 0
        with self.connect() as db:
            result['pending_sync'] = bool(
                db.execute(
                    'SELECT 1 FROM pending_sync WHERE kind=? AND account_key=?', (self.kind, self.account_key)
                ).fetchone()
            )
            claims = db.execute(
                'SELECT * FROM risk_claims LEFT JOIN strategy_owner USING(kind,account_key,task_id) WHERE kind=? AND account_key=?',
                (self.kind, self.account_key),
            ).fetchall()
        for claim in claims:
            symbol = claim['symbol']
            exchange, instrument = symbol.split('.', 1)
            observed = sum(
                (p.get('pos_long', 0) or 0) + (p.get('pos_short', 0) or 0)
                for p in result['positions']
                if p.get('exchange_id') == exchange and p.get('instrument_id') == instrument
            )
            if claim['strategy'] == getattr(self, 'strategy', None):
                result.setdefault('strategy_symbols', []).append(symbol)
            missing = max(0, claim['gross'] - observed)
            if missing:
                result['positions'].append(
                    {
                        'exchange_id': exchange,
                        'instrument_id': instrument,
                        'pos_long': missing,
                        'pos_short': 0,
                    }
                )
                extra_margin += missing * claim['price'] * claim['multiple'] * rate
            for order in json.loads(claim['pending']):
                seen = orders.get(order['order_id'])
                quantity = max(order['volume_left'], (seen or {}).get('volume_left', 0))
                orders[order['order_id']] = {
                    **(seen or {}),
                    **order,
                    'volume_left': quantity,
                    'status': 'ALIVE',
                }
                if order['offset'] == 'OPEN' and (seen is None or not seen.get('exchange_order_id')):
                    extra_margin += quantity * order['limit_price'] * claim['multiple'] * rate
        result['orders'] = list(orders.values())
        return result, extra_margin

    def open_operations_since(self, stamp):
        with self.connect() as db:
            return db.execute(
                "SELECT COUNT(*) FROM audit WHERE kind=? AND account_key=? AND event_type='ORDER_INTENT' AND created>=? AND json_extract(data,'$.offset')='OPEN'",
                (self.kind, self.account_key, stamp),
            ).fetchone()[0]

    def reserve_operation(self, operation, exchange, config, task_id, order_id, emergency=False):
        """持账户锁调用；跨任务共享限频，开仓不能消耗预留减仓预算，撤单可稍后重试。"""
        if operation not in ('open', 'close', 'cancel'):
            raise ValueError('未知操作类型')
        now = time.time()
        with self.connect() as db:
            rows = db.execute(
                'SELECT created,operation,exchange_id FROM operation_budget WHERE kind=? AND account_key=? AND created>?',
                (self.kind, self.account_key, now - 60),
            ).fetchall()
            total = config['max_operations_per_minute']
            minute_limit = total - config['reduce_reserve'] if operation == 'open' else total
            second_limit = (
                config['max_cancel_per_second'] if operation == 'cancel' else config['max_insert_per_second']
            )
            # 清理仍有界，但可使用额外减仓/撤单预算，不被开仓计数堵死。
            if emergency:
                minute_limit += config['reduce_reserve']
                second_limit *= 2
            related = [row for row in rows if (row['operation'] == 'cancel') == (operation == 'cancel')]
            if len(rows) >= minute_limit or sum(row['created'] > now - 1 for row in related) >= second_limit:
                return False
            day = getattr(self, 'trading_day', None)
            if day:
                db.execute(
                    'INSERT INTO daily_flow VALUES(?,?,?,?,?,1) ON CONFLICT DO UPDATE SET count=count+1',
                    (self.kind, self.account_key, day, exchange, operation),
                )
            db.execute(
                'INSERT INTO operation_budget VALUES(?,?,?,?,?,?,?)',
                (now, self.kind, self.account_key, exchange, operation, task_id, order_id),
            )
            db.execute('DELETE FROM operation_budget WHERE created<?', (now - 86400,))
            return True

    def operation_summary(self):
        with self.connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    'SELECT exchange_id,operation,COUNT(*) AS count FROM operation_budget WHERE kind=? AND account_key=? AND created>? GROUP BY exchange_id,operation',
                    (self.kind, self.account_key, time.time() - 60),
                )
            ]

    @contextmanager
    def connect(self):
        db = None
        try:
            db = sqlite3.connect(self.path, timeout=0.15)
            db.row_factory = sqlite3.Row
            yield db
            db.commit()
        except sqlite3.Error as exc:
            obs.exception('AUDIT_WRITE_FAILED', '独立交易账本不可用，禁止提交新委托', exc, kind=self.kind)
            raise AuditUnavailable('交易账本不可写，禁止新增委托；请核对账户并检查磁盘或数据库') from None
        finally:
            if db:
                db.close()

    def append(self, event_type, data, task_id='', order_id='', symbol='', event_key=None):
        event_key = event_key or uuid.uuid4().hex
        payload = json.dumps(data, ensure_ascii=False, allow_nan=False)
        with self.connect() as db:
            db.execute(
                'INSERT OR IGNORE INTO audit(event_key,created,kind,account_key,task_id,order_id,symbol,event_type,data) VALUES(?,?,?,?,?,?,?,?,?)',
                (
                    event_key,
                    time.time(),
                    self.kind,
                    self.account_key,
                    task_id,
                    order_id,
                    symbol,
                    event_type,
                    payload,
                ),
            )
        return event_key

    def capture(self, snapshot):
        """记录状态变化和独立成交，重复回报通过稳定键去重；不保存账号及 SDK 原始文字。"""
        changes = []
        for event_type, rows, keys in (
            (
                'ORDER_REPORT',
                snapshot.get('orders', []),
                'direction offset volume_orign volume_left limit_price status exchange_order_id',
            ),
            (
                'TRADE',
                snapshot.get('trades', []),
                'trade_id direction offset price volume commission trade_date_time',
            ),
        ):
            for row in rows:
                oid = row.get('order_id', '')
                symbol = row.get('exchange_id', '') + '.' + row.get('instrument_id', '')
                data = {k: row.get(k) for k in keys.split()}
                data['order_id'] = oid
                payload = json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False)
                digest = hashlib.sha256(payload.encode()).hexdigest()
                stable = ':'.join((self.kind, self.account_key, event_type, oid, digest))
                if self.cache.get((event_type, oid, row.get('trade_id', ''))) == digest:
                    continue
                match = re.match(r'QT_([a-f0-9]{16})_', oid)
                changes.append(
                    (
                        stable,
                        time.time(),
                        self.kind,
                        self.account_key,
                        match.group(1) if match else '',
                        oid,
                        symbol,
                        event_type,
                        payload,
                        (event_type, oid, row.get('trade_id', '')),
                        digest,
                    )
                )
        if not changes:
            self.capture_positions(snapshot)
            return
        with self.connect() as db:
            db.executemany(
                'INSERT OR IGNORE INTO audit(event_key,created,kind,account_key,task_id,order_id,symbol,event_type,data) VALUES(?,?,?,?,?,?,?,?,?)',
                [row[:9] for row in changes],
            )
        for row in changes:
            self.cache[row[9]] = row[10]
        if len(self.cache) > 20000:
            self.cache = dict(list(self.cache.items())[-10000:])
        self.capture_positions(snapshot)

    def capture_positions(self, snapshot):
        """记录账户持仓变化，消失的持仓明确记为空仓，不自动认领到某个策略。"""
        current = {
            p.get('exchange_id', '') + '.' + p.get('instrument_id', ''): {
                k: p.get(k) for k in ('pos_long', 'pos_short', 'open_price_long', 'open_price_short')
            }
            for p in snapshot.get('positions', [])
        }
        for symbol in self.positions.keys() | current.keys():
            data = current.get(symbol, {'pos_long': 0, 'pos_short': 0})
            if self.positions.get(symbol) != data:
                self.append('POSITION', data, symbol=symbol)
        self.positions = current

    def day_state(self, day, equity, loss_limit):
        """首次观察权益作为自然日基准，持久化锁定；重新连接不能清零当日亏损熔断。"""
        with self.connect() as db:
            db.execute(
                'INSERT OR IGNORE INTO risk_days(kind,account_key,day,baseline) VALUES(?,?,?,?)',
                (self.kind, self.account_key, day, equity),
            )
            row = db.execute(
                'SELECT * FROM risk_days WHERE kind=? AND account_key=? AND day=?',
                (self.kind, self.account_key, day),
            ).fetchone()
            halted = bool(row['halted']) or (loss_limit > 0 and row['baseline'] - equity >= loss_limit)
            if halted:
                db.execute(
                    'UPDATE risk_days SET halted=1 WHERE kind=? AND account_key=? AND day=?',
                    (self.kind, self.account_key, day),
                )
            return halted


def read(kind='', task_id='', limit=200, order_id=''):
    """审计只读接口，不提供覆盖和清除历史交易流水的接口。"""
    path = DATA / 'audit.sqlite3'
    if not path.exists():
        return []
    db = sqlite3.connect('file:' + path.as_posix() + '?mode=ro', uri=True, timeout=0.15)
    db.row_factory = sqlite3.Row
    try:
        where = []
        args = []
        if kind:
            where.append('kind=?')
            args.append(kind)
        if task_id:
            where.append('task_id=?')
            args.append(task_id)
        if order_id:
            where.append("order_id=?")
            args.append(order_id)
        sql = (
            'SELECT * FROM audit'
            + (' WHERE ' + ' AND '.join(where) if where else '')
            + ' ORDER BY seq DESC LIMIT ?'
        )
        rows = [dict(row) for row in db.execute(sql, (*args, limit))]
        for row in rows:
            row['data'] = json.loads(row['data'])
        return rows
    finally:
        db.close()


def order_events(seq: int, after: int = 0, *, task_view=False) -> dict:
    """从指定任务流水定位同一账户、合约和委托。按入库顺序向后读取，不触发建库或补单。"""
    path = DATA / "audit.sqlite3"
    if not path.exists():
        raise LookupError("审计账本不存在")
    db = sqlite3.connect("file:" + path.as_posix() + "?mode=ro", uri=True, timeout=0.15)
    db.row_factory = sqlite3.Row
    try:
        entries = db.execute(
            """SELECT e.seq,e.created,e.event_type,e.data,e.kind,e.task_id,e.order_id,e.symbol,CASE WHEN e.event_type='SIGNAL' THEN e.event_key END AS signal_id
            FROM audit a JOIN audit e ON e.kind=a.kind AND e.account_key=a.account_key
              AND e.task_id=a.task_id AND (? OR e.order_id=a.order_id) AND e.symbol=a.symbol
            WHERE a.seq=? AND a.task_id<>'' AND (? OR a.order_id<>'') AND e.seq>?
            ORDER BY e.seq LIMIT 101""",
            (task_view, seq, task_view, after),
        ).fetchall()
        if not entries:
            raise LookupError("没有对应的任务委托流水")
        return {
            "events": [{**dict(row), "data": json.loads(row["data"])} for row in entries[:100]],
            "more": len(entries) > 100,
        }
    finally:
        db.close()


def release_task_claim(task_id, identity=None):
    """仅供已明确人工核对且当前账户空仓无挂单的记录处理流程调用。"""
    path = DATA / 'audit.sqlite3'
    if not path.exists():
        return
    with sqlite3.connect(path, timeout=0.15) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'risk_claims' not in tables:
            return
        rows = db.execute(
            'SELECT kind,account_key,symbol FROM risk_claims WHERE task_id=?', (task_id,)
        ).fetchall()
    for kind, account_key, symbol in rows:
        if identity != account_key:
            raise ValueError('账户身份不符')
        audit = Ledger(kind, account_key)
        with audit.order_lock():
            audit.claim(task_id, symbol, 0, [], 0, 0, reason='manual')
            audit.sync(task_id, symbol, False)
            audit.append(
                'MANUAL_RECONCILIATION',
                {
                    'cleared': True,
                    'basis': '账户身份相符且观察快照为空仓无挂单',
                    'actor': '本机管理员',
                    'identity': account_key[:12],
                },
                task_id=task_id,
                symbol=symbol,
            )
