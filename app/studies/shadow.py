"""按现有模拟账户观察估算在仓及未成交开仓风险。仅消费只读快照。"""

import time
from collections import defaultdict

from pydantic import BaseModel, ConfigDict, Field

from .. import store
from .attribution import digest
from .portfolio import SECTORS, exceeded


class Budget(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    notional: float = Field(gt=0, le=1e12)
    shock: float = Field(gt=0, le=1)
    sector: float = Field(gt=0, le=1e12)


def monitor(budget):
    snap = store.meta('broker', {})
    if snap.get('state') != 'connected' or not 0 <= time.time() - snap['updated_at'] <= 10:
        raise ValueError('快期模拟观察未连接或已过期')
    catalog = store.meta('contracts', {})
    if not 0 <= time.time() - catalog.get('updated_at', 0) <= 86400:
        raise ValueError('合约目录已过期，无法确认合约乘数')
    instruments = {r['instrument_id']: r for r in catalog['records']}
    rows = []
    unknown = []
    sectors = defaultdict(float)
    products = defaultdict(float)
    masks = defaultdict(set)

    def mark(o, buy, sell, kind, price):
        name = o['exchange_id'] + '.' + o['instrument_id']
        meta = instruments.get(name, {})
        multiple = meta.get('volume_multiple')
        product = (meta.get('product_id') or '').split('.')[-1].lower()
        gross = buy + sell
        if product and buy:
            masks[product].add('long')
        if product and sell:
            masks[product].add('short')
        if not product or not price or price <= 0 or not multiple or multiple <= 0:
            unknown.append(name)
            return
        sector = SECTORS.get(product, '未分类')
        total = gross * price * multiple
        sectors[sector] += total
        products[product] += (buy - sell) * price * multiple
        rows.append(
            dict(
                symbol=name,
                sector=sector,
                kind=kind,
                buy=buy,
                sell=sell,
                price=price,
                multiple=multiple,
                gross=total,
            )
        )

    for o in snap['positions']:
        mark(o, o['pos_long'], o['pos_short'], 'position', o.get('last_price'))
    for o in snap['orders']:
        if o['status'] == 'ALIVE' and o['offset'] == 'OPEN' and o['volume_left']:
            n = o['volume_left']
            mark(
                o,
                n if o['direction'] == 'BUY' else 0,
                n if o['direction'] == 'SELL' else 0,
                'pending',
                o.get('limit_price'),
            )
    gross = sum(sectors.values())
    output = dict(
        observed=snap['updated_at'],
        catalog=catalog['updated_at'],
        budget=budget.model_dump(),
        gross=gross,
        stress=gross * budget.shock,
        exceeded=exceeded(gross, budget.notional, unknown),
        sector_exceeded=exceeded(max(sectors.values(), default=0), budget.sector, unknown),
        sectors=dict(sectors),
        products=dict(products),
        over=[k for k, v in sectors.items() if v > budget.sector],
        conflicts=sorted(k for k, v in masks.items() if len(v) > 1),
        missing=sorted(set(unknown)),
        rows=rows,
        external=snap.get('reconciliation', {}).get('external', []),
    )
    output['sha256'] = digest(output)
    return output
