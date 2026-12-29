"""内置策略断点。只保存可核对的数值，禁止反序列化脚本对象或重放历史委托。"""

import hashlib
import json
import math
import os
import time

import psutil

from . import VERSION, futures, ledger, registry, risk, runtime_health, store


def digest(config):
    data = {k: v for k, v in config.items() if k != 'config_sha256'}
    return hashlib.sha256(
        json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    ).hexdigest()


def fills(symbol, snap):
    """只比较同合约的成交事实，手续费补报和列表排序不影响归属。"""
    return {
        (
            t['order_id'],
            t['trade_id'],
            t['trade_date_time'],
            t['direction'],
            t['offset'],
            t['volume'],
            t['price'],
        )
        for t in snap['trades']
        if (t.get('exchange_id'), t.get('instrument_id')) == tuple(symbol.split('.', 1))
    }


def fill_digest(symbol, snap):
    return digest({'fills': sorted(map(store.dump, fills(symbol, snap)))})


def checkpoint(r, pos):
    scope = r.script_scope
    name = r.config.get('binding', {}).get('template')
    cursor = scope.get('last_day' if name == 'kama_atr' else 'last_bar')
    frame = r.main_frame()
    net = pos['net']
    if (
        not name
        or r.kind == 'backtest'
        or not cursor
        or not net
        or frame is None
        or r.fill_net != net
        or r.target != net
        or r.pending_claims()
        or r.uncertain_since is not None
        or r.conflict
        or r.loss_locked
        or (
            r.pending_fees and r.gateway.risk.config['enabled'] and r.gateway.risk.config['max_strategy_loss']
        )
        or r.rejects
        or r.unpriced
        or r.unconfirmed_fills
        or r.failed_targets
        or r.flatten
        or r.recheck_before is not None
        or not math.isfinite(r.fill_cost)
        or not math.isfinite(r.fill_fees)
        or not r.gateway.ledger.trading_day
        or r.gateway.risk.config != r.config.get('recovery_risk')
    ):
        return None
    return dict(
        pid=os.getpid(),
        cursor=int(cursor),
        length=len(frame),
        target=net,
        position=pos,
        cost=r.fill_cost,
        fees=r.fill_fees,
        fee_rows=dict(r.fee_rows),
        day=r.gateway.ledger.trading_day,
        fill_digest=fill_digest(r.symbol, r.gateway.snapshot()),
        stamp=time.time(),
        digest=r.config['config_sha256'],
    )


def valid(task, rules, key):
    c = task['config']
    cp = task['result'].get('checkpoint')
    rows = store.rows(
        'SELECT * FROM strategies WHERE id=? AND enabled=1 AND deleted=0', (c.get('strategy_id'),)
    )
    if (
        not cp
        or not cp.get('fill_digest')
        or 'fee_rows' not in cp
        or psutil.pid_exists(cp['pid'])
        or runtime_health.halt_path('native-' + task['id']).exists()
        or runtime_health.halt_path('live_broker' if task['kind'] == 'live' else 'broker').exists()
        or not rows
        or task['command'] == 'flatten'
        or task['result'].get('cleanup_error')
        or cp['target'] != task['result']['position']['net']
        or cp['digest'] != digest(c)
        or c['app_version'] != VERSION
        or c['recovery_risk'] != rules
        or (task['kind'] == 'live' and c['account_key'] != key)
    ):
        return False
    try:
        with ledger.Ledger(task['kind'], c['identity']).connect() as db:
            if not db.execute(
                """SELECT 1 FROM risk_claims WHERE kind=? AND account_key=? AND symbol=?
                AND task_id=? AND gross=? AND pending='[]'""",
                (task['kind'], c['identity'], c['symbol'], task['id'], abs(cp['target'])),
            ).fetchone():
                return False
        snap = registry.snapshot(rows[0]['plugin'])
        return bool(
            registry.research.template(snap['source'])
            and snap == c['snapshot']
            and registry.validate_spec(snap['spec'], rows[0]['params']) == c['params']
        )
    except (ValueError, OSError, ledger.AuditUnavailable):
        return False


def verify(r, api, sdk, order):
    """预取同周期行情后重读交易快照。跨交易日或缺多根主周期时停止。"""
    cp = order['checkpoint']
    frame = sdk.get_kline_serial(api, r.symbol, r.config['bar_seconds'], data_length=cp['length'])
    g = r.gateway
    g.update_connections()
    snap = g.snapshot()
    g.ledger.capture(snap)
    old = store.task(order['parent'])
    if (
        not g.trade_connected
        or not g.market_connected
        or not sdk.is_serial_ready(api, frame)
        or cp['cursor'] not in frame.datetime.iloc[-2:].values
        or cp['day'] != futures.trading_day(r.calendar)
        or cp['position'] != g.position(r.symbol)
        or cp.get('fill_digest') != fill_digest(r.symbol, snap)
        or not old
        or old['reviewed_at']
        or old['result'].get('checkpoint') != cp
        or not valid(old, risk.validate(store.meta('risk_' + r.kind, {})), r.config.get('account_key'))
        or any(
            o['status'] == 'ALIVE' and o['exchange_id'] + '.' + o['instrument_id'] == r.symbol
            for o in snap['orders']
        )
    ):
        raise RuntimeError('恢复核对失败，行情缺口、交易日、持仓或策略有变')
    r.fill_net = r.target = cp['target']
    r.fill_cost, r.fill_fees = cp['cost'], cp['fees']
    r.fee_rows = dict(cp['fee_rows'])
    r.pending_fees = {k for k, v in r.fee_rows.items() if v is None}
    r.update_fills(snap['trades'])
    if r.fee_rows != cp['fee_rows']:
        raise RuntimeError('恢复核对失败，原任务成交手续费发生变化')
    r.restore_pending = cp


def restore(r):
    cp = r.restore_pending
    name = r.config['binding']['template']
    r.script_scope['last_day' if name == 'kama_atr' else 'last_bar'] = cp['cursor']
    if name == 'daily_trend_ma20':
        r.script_scope['target'] = cp['target']
    r.restore_pending = None


def transfer(db, book, scope, task, order):
    row = db.execute(
        'SELECT details FROM claim_details WHERE kind=? AND account_key=? AND task_id=?',
        (*scope[:2], order['parent']),
    ).fetchone()
    if not row or json.loads(row[0])['state']['position'] != order['checkpoint']['position']:
        raise RuntimeError('恢复核对失败，原始持仓明细不一致')
    if db.execute(
        """SELECT 1 FROM audit WHERE kind=? AND account_key=? AND symbol=? AND created>=?
        AND event_type IN ('ORDER_INTENT','ORDER_REPORT','TRADE','CANCEL_REQUEST')
        UNION ALL SELECT 1 FROM pending_sync WHERE kind=? AND account_key=? AND symbol=?""",
        (*scope, order['checkpoint']['stamp'], *scope),
    ).fetchone():
        raise RuntimeError('恢复核对失败，断点之后存在交易变化或待核对委托')
    book.strategy = order['strategy']
    db.execute('INSERT INTO strategy_owner VALUES(?,?,?,?)', (*scope[:2], task, book.strategy))
