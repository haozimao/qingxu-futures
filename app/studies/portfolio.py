"""只读估值和组合压力。按选定任务的最后快照估算，不改写账户、保证金或风控。"""

import re
import statistics
from collections import defaultdict
from itertools import combinations

from .attribution import performance

SECTORS = {
    key: sector
    for sector, names in {
        "黑色": "rb hc i j jm ss sf sm",
        "有色": "cu al zn pb sn ni ao bc",
        "贵金属": "au ag",
        "能源化工": "sc bu fu lu ru nr ta ma eg pp l v pg eb br sa ur",
        "农产品": "m y p a b c cs cf sr oi rm ap jd lh pk",
        "股指期货": "if ic ih im",
        "国债期货": "ts tf t tl",
    }.items()
    for key in names.split()
}


def margin(balance, price, multiple, net, settings):
    def view(lots, rate):
        amount = price * multiple * abs(lots) * rate
        return dict(
            lots=lots,
            rate=rate,
            margin=amount,
            available=balance - amount,
            risk=amount / balance if balance > 0 else None,
        )

    after = net + settings['delta']
    return [view(net, settings['margin']), view(after, settings['margin']), view(after, settings['raised'])]


def exceeded(known, limit, missing):
    """已估总敞口是下界。缺项时只能确认已经超限，不能确认预算充足。"""
    return True if known > limit else None if missing else False


def portfolio(rows, settings, *, legacy=False):
    sectors = defaultdict(float)
    products = defaultdict(float)
    exposures = {}
    directions = defaultdict(set)
    series = {}
    unavailable = []
    for r in rows:
        if (
            not r.get("pnl")
            or not r.get('mark')
            or r['mark'] <= 0
            or not r.get('multiple')
            or r['multiple'] <= 0
        ):
            unavailable.append(r['id'])
            continue
        symbol = r["symbol"]
        product = re.sub('[0-9]', '', symbol.split('.')[-1]).lower()
        net = r['pnl']['position']
        value = net * r['mark'] * r['multiple']
        exposures[r['id']] = value
        if net:
            directions[product].add(net > 0)
        sectors[SECTORS.get(product, '未分类')] += abs(value)
        products[product] += value
        r['scenario'] = margin(settings['capital'], r['mark'], r['multiple'], net, settings)
        if r.get('daily'):
            series[r['id']] = {t['day']: t['change'] for t in r['daily']['series']}
    correlations = []
    for a, b in combinations(series, 2):
        overlap = sorted(series[a].keys() & series[b].keys())
        x, y = ([series[k][d] for d in overlap] for k in (a, b))
        valid = len(x) >= 3 and len(set(x)) > 1 and len(set(y)) > 1
        correlations.append(
            dict(a=a, b=b, days=len(x), value=statistics.correlation(x, y) if valid else None)
        )
    common = sorted(set.intersection(*(set(s) for s in series.values()))) if series else []
    daily = {}
    nav = 1
    if len(series) == len(rows):
        for day in common:
            nav *= 1 + statistics.mean(s[day] for s in series.values())
            daily[day] = dict(account=dict(balance=nav))
    gross = sum(abs(x) for x in exposures.values())
    return dict(
        products=dict(products),
        sectors=dict(sectors),
        exposures=exposures,
        gross=gross,
        missing=unavailable,
        conflicts=sorted(k for k, v in directions.items() if len(v) > 1),
        limit=settings['budget'],
        exceeded=exceeded(gross, settings['budget'], [] if legacy else unavailable),
        correlations=correlations,
        equal_weight=performance(daily, 1, settings["annual"], settings["rate"]),
    )
