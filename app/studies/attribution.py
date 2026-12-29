"""按实际成交和期末标记拆分收益，压力情景与原始记录分开。"""

import hashlib
import json
from collections import defaultdict

from ..adapters.tqsdk.analytics import ratios


def digest(data):
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    ).hexdigest()


def performance(daily, initial, annual, rate):
    series = []
    prev = initial
    peak = nav = 1.0
    drawdown = 0.0
    for day, entry in sorted(daily.items()):
        account = entry['account']
        cash = account.get('deposit', 0)
        out = account.get('withdraw', 0)
        end = account.get('balance')
        if None in (end, cash, out, prev) or prev <= 0:
            return None
        change = (end - cash + out - prev) / prev
        nav *= 1 + change
        peak = max(peak, nav)
        drawdown = max(drawdown, 1 - nav / peak)
        series.append(dict(day=day, change=change, nav=nav))
        prev = end
    metrics = ratios([row['change'] for row in series], drawdown, annual, rate) if len(series) > 1 else {}
    return dict(series=series, metrics=metrics, drawdown=drawdown, total=nav - 1) if series else None


def fills(rows, multiple, mark, expected):
    """仅对从空仓开始的单向净仓计算。按时间排序，保留同时间的原始次序。"""
    net = realized = avg = fees = volume = 0
    cycles = []
    gross = cost = lots = 0
    for t in sorted(rows, key=lambda t: t.get('trade_date_time') or 0):
        price, n, fee = t.get('price'), t.get('volume'), t.get('commission')
        if (
            t.get('offset') not in ('OPEN', 'CLOSE', 'CLOSETODAY')
            or price is None
            or not n
            or n < 0
            or t.get('direction') not in ('BUY', 'SELL')
        ):
            raise ValueError('成交信息不完整')
        step = n if t['direction'] == 'BUY' else -n
        closing = net * step < 0
        if (closing and n > abs(net)) or closing != (t.get('offset') in ('CLOSE', 'CLOSETODAY')):
            raise ValueError('开平或仓位无法核对')
        if closing:
            gross += (avg - price) * step * multiple
        else:
            avg = (avg * abs(net) + price * n) / (abs(net) + n)
        net += step
        lots += n
        cost = None if fee is None or cost is None else cost + fee
        if not net:
            cycles.append((gross, cost, lots))
            gross = cost = lots = 0
    if expected != net or (net and mark is None):
        raise ValueError('期末净仓或标记价格无法核对')
    realized = sum(c[0] for c in cycles) + gross
    floating = (mark - avg) * net * multiple if net else 0
    volume = sum(c[2] for c in cycles) + lots
    fees = None if cost is None or any(c[1] is None for c in cycles) else sum(c[1] for c in cycles) + cost
    return dict(
        realized=realized,
        floating=floating,
        volume=volume,
        fees=fees,
        net=None if fees is None else realized + floating - fees,
        position=net,
    ), cycles


def analyze(task, settings):
    cfg, r = task["config"], task["result"]
    row = dict(
        id=task["id"],
        kind=task["kind"],
        status=task["status"],
        strategy=cfg.get("strategy_id"),
        symbol=cfg.get("symbol"),
        params=cfg.get("params", {}),
        start=cfg.get("start"),
        end=cfg.get("end"),
        experiment=cfg.get("experiment"),
        revision=cfg.get("snapshot", {}).get("spec", {}).get("revision"),
        config=cfg.get("config_sha256"),
        sdk=cfg.get("sdk_version"),
        app=cfg.get("app_version"),
        result_hash=digest(r),
        quotes=r.get('research_assumptions', {}).get('quote_sha256'),
        costs=r.get("sim_costs"),
        fault=(r.get("fault") or {}).get("code"),
    )
    if task['status'] not in ('completed', 'stopped'):
        return dict(row, reason="未正常结束")
    quote = r.get('quote', {})
    multiple = quote.get('volume_multiple')
    tick = quote.get('price_tick')
    pos = r.get('position', {})
    if not multiple or multiple < 0 or 'net' not in pos or pos.get('long') and pos.get('short'):
        return dict(row, reason='合约乘数或单向持仓未知')
    try:
        pnl, cycles = fills(r['trades'], multiple, quote.get('last_price'), pos['net'])
    except (ValueError, KeyError) as exc:
        return dict(row, reason=str(exc))
    every = settings['miss_every']
    omitted = cycles[every - 1 :: every] if every else []
    remaining = pnl['volume'] - sum(x[2] for x in omitted)
    friction = remaining * settings['ticks'] * tick * multiple if tick and tick > 0 else None
    stress = None
    if pnl["net"] is not None and (friction is not None or not settings['ticks']):
        stress = (
            pnl['net']
            - sum(c[0] - c[1] for c in omitted)
            - (pnl['fees'] - sum(c[1] for c in omitted)) * (settings['fee_factor'] - 1)
            - (friction or 0)
        )
    row.update(
        pnl=pnl,
        stress=stress,
        slippage=friction,
        omitted=len(omitted),
        cycles=len(cycles),
        multiple=multiple,
        tick=tick,
        mark=quote.get('last_price'),
    )
    if task["kind"] == "backtest":
        account = r.get('account', {}).get("balance")
        initial = cfg.get("balance")
        total = None if None in (account, initial) else account - initial
        row.update(
            account=total,
            residual=None if None in (total, pnl['net']) else total - pnl['net'],
            daily=performance(r.get('daily', {}), initial, settings['annual'], settings['rate']),
        )
    return row


def group(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[(row['strategy'], row['kind'])].append(row)
    result = []
    for (strategy, kind), items in groups.items():
        values = [i.get('pnl', {}).get('net') for i in items]
        result.append(
            dict(
                strategy=strategy,
                kind=kind,
                count=len(values),
                unknown=values.count(None),
                net=None if None in values else sum(values),
                average=None if None in values else sum(values) / len(values),
            )
        )
    return result
