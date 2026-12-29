"""按选中任务生成可复核研究快照，账户资金按交易日去重，拒绝跨账户混加。"""

import json

from pydantic import BaseModel, ConfigDict, Field

from .. import VERSION, store
from ..ledger import Ledger
from . import simulation_days
from .attribution import analyze, digest, group
from .experiments import compare
from .portfolio import portfolio


class Study(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, validate_default=True)
    ids: list[str] = Field(min_length=1, max_length=24)
    ticks: float = Field(default=1, ge=0, le=1000)
    fee_factor: float = Field(default=1, ge=0, le=100)
    miss_every: int = Field(default=0, ge=0, le=20000)
    annual: int = Field(default=250, ge=1, le=366)
    rate: float = Field(default=0.025, ge=0, le=1)
    capital: float = Field(default=100000, gt=0, le=1e10)
    margin: float = Field(default=0.12, gt=0, le=1)
    raised: float = Field(default=0.18, gt=0, le=1)
    delta: int = Field(default=0, ge=-10000, le=10000)
    budget: float = Field(default=500000, gt=0, le=1e12)


def account_days(identity, expected):
    if not expected:
        return []
    with Ledger("simulation", identity).connect() as db:
        saved = db.execute(
            "SELECT day,summary FROM settlements WHERE account_key=? AND kind='simulation' AND day BETWEEN ? AND ? ORDER BY day",
            (identity, min(expected), max(expected)),
        ).fetchall()
    days = []
    for day, payload in saved:
        if day not in expected:
            continue
        s = json.loads(payload)
        end_value, before, cash, out = (s.get(k) for k in ('balance', 'pre_balance', 'deposit', 'withdraw'))
        value = None if None in (end_value, before, cash, out) else end_value - before - cash + out
        days.append(dict(day=day, net=value, commission=s.get("commission"), observed=s["observed"]))
    return days


def select(data, fields):
    return {key: data[key] for key in fields.split() if key in data}


def freeze_task(task):
    """只封存计算需要的数值和出处，排除身份、脚本、日志、交易编号及确认令牌。"""
    cfg, r = task['config'], task['result']
    config = select(
        cfg,
        "strategy_id symbol params start end experiment config_sha256 sdk_version app_version balance commission bar_seconds split_mode",
    )
    config['snapshot'] = dict(spec=select(cfg.get("snapshot", {}).get("spec", {}), "revision"))
    result = select(r, "updated_at sim_costs")
    result.update(
        quote=select(r.get("quote", {}), "last_price price_tick volume_multiple"),
        position=select(r.get("position", {}), "net long short"),
        account=select(r.get("account", {}), "balance"),
        research_assumptions=select(
            r.get("research_assumptions", {}), "quote_sha256 quote_source first_quote last_quote"
        ),
        fault=select(r.get("fault") or {}, "code"),
        daily={
            d: dict(account=select(x.get("account", {}), "deposit withdraw balance"))
            for d, x in r.get("daily", {}).items()
        },
    )
    if "trades" in r:
        result["trades"] = [
            select(t, "trade_date_time direction offset price volume commission") for t in r["trades"]
        ]
    return dict(select(task, "id kind status created updated"), config=config, result=result)


def report(request):
    if len(set(request.ids)) != len(request.ids) or request.raised < request.margin:
        raise ValueError("任务重复或压力保证金率低于基准")
    frozen = []
    scopes = set()
    for tid in request.ids:
        task = store.task(tid)
        if not task or task['kind'] not in ('backtest', 'simulation') or task.get("location") == 'trash':
            raise ValueError("仅支持保留的历史回测或快期模拟任务")
        scopes.add((task['kind'], task['config'].get('identity')))
        frozen.append(freeze_task(task))
    if len(scopes) != 1:
        raise ValueError("请分开分析不同账户或运行模式")
    kind, identity = scopes.pop()
    records = []
    if kind == "simulation":
        if not identity:
            raise ValueError("历史任务缺少账户身份")
        simulation_days.assign(frozen)
        records = account_days(identity, {day for t in frozen for day in t['day_scope']['days']})
    output = replay(frozen, request.model_dump(), records)
    # 以原始 JSON 文本导出，保留纳秒时间戳和浮点精度。
    output['archive'] = store.dump(dict(tasks=frozen, days=records, report=output))
    return output


def replay(frozen, settings, records, *, version=VERSION, legacy=False):
    items = []
    for task in frozen:
        row = analyze(task, settings)
        row['observed'] = task['result'].get('updated_at', task['updated'])
        row['created'] = task['created']
        if 'day_scope' in task:
            row['day_scope'] = task['day_scope']
        items.append(row)
    account = None
    if frozen[0]["kind"] == "simulation":
        values = [r["net"] for r in records]
        total = sum(values) if values and None not in values else None
        nets = [r.get('pnl', {}).get('net') for r in items]
        account = dict(
            days=records, net=total, residual=None if total is None or None in nets else total - sum(nets)
        )
        # 旧归档沿用原报告口径，重算不读取当前日历。
        if 'day_scope' in frozen[0]:
            gaps = simulation_days.coverage(frozen, records)
            account['coverage'] = gaps
            if any(gaps.values()):
                account.update(net=None, residual=None)
    output = dict(
        version=version,
        settings=settings,
        rows=items,
        groups=group(items),
        account=account,
        portfolio=portfolio(items, settings, legacy=legacy),
        folds=compare(items, legacy=legacy),
    )
    if not legacy:
        output['analysis_version'] = 2
    output["sha256"] = digest(output)
    return output
