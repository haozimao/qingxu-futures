"""按日历窗口冻结参数实验，复用原生回测入参和任务队列。"""

import time
import uuid
from datetime import date, timedelta
from itertools import product

from pydantic import BaseModel, ConfigDict, Field

from .. import store
from .attribution import digest


class Plan(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    strategy_id: str
    symbol: str = Field(pattern=r'^(SHFE|DCE|CZCE|INE|GFEX|CFFEX)\.[a-zA-Z]{1,4}[0-9]{3,4}$')
    start: date
    bar_seconds: int = Field(ge=1, le=2419200)
    balance: float = Field(default=100000, gt=0, le=1e8)
    commission: float = Field(default=5, ge=0, le=10000)
    grid: dict[str, list[int | float]]
    train: int = Field(ge=2, le=365)
    validation: int = Field(ge=2, le=365)
    test: int = Field(ge=2, le=365)
    folds: int = Field(ge=1, le=2)
    tag: str = Field(default="", max_length=48)
    confirmation: str = ""


def design(plan):
    cells = 1
    for values in plan.grid.values():
        cells *= len(values)
        if not values or len(set(values)) != len(values):
            raise ValueError('参数取值不能为空或重复')
    if not 1 <= len(plan.grid) <= 2 or cells < 2 or cells * 3 * plan.folds > 12:
        raise ValueError('请选择一至两个参数，至少两组取值，总任务数不能超过 12')
    if plan.start.year < 1990 or plan.start >= date.today():
        raise ValueError('请选择已结束的历史区间')
    names = sorted(plan.grid)
    for fold in range(plan.folds):
        start = plan.start + timedelta(days=fold * plan.test)
        for phase in ("train", "validation", "test"):
            end = start + timedelta(days=getattr(plan, phase) - 1)
            for args in product(*(plan.grid[k] for k in names)):
                yield dict(
                    tag=plan.tag,
                    fold=fold + 1,
                    phase=phase,
                    start=str(start),
                    end=str(end),
                    values=dict(zip(names, args)),
                )
            start = end + timedelta(days=1)


def submit(plan, freeze):
    configs = [freeze(slot) for slot in design(plan)]
    for i, cfg in enumerate(configs):
        cfg["experiment"].update(sequence=i, width=len(configs) // (3 * plan.folds))
    preview = [
        dict(
            **c['experiment'],
            params=c['params'],
            quotes=c['binding']['quotes'],
            dynamic=c['binding']['dynamic'],
            contracts=c['binding'].get('contracts', {}),
            source=c['binding']['bound_source'],
        )
        for c in configs
    ]
    if (
        len({c['snapshot']['spec']['revision'] for c in configs}) != 1
        or len({digest(c['binding']['dependencies']) for c in configs}) != 1
    ):
        raise ValueError('策略或依赖发生变动，请重新预览')
    key = digest(configs)
    if not plan.confirmation:
        return dict(cells=preview, digest=key)
    if plan.confirmation != key:
        raise ValueError('预览已改变，请重新核对')
    with store.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        token = "research:" + key
        previous = db.execute("SELECT value FROM meta WHERE key=?", (token,)).fetchone()
        if previous:
            raise ValueError("同一冻结实验已经提交，请查看研究记录")
        if (
            db.execute(
                "SELECT COUNT(*) FROM tasks WHERE status IN ('queued','starting','running','stopping')"
            ).fetchone()[0]
            + len(configs)
            > 12
        ):
            raise ValueError("当前队列容量不足，未创建任务")
        ids = []
        for cfg in configs:
            cfg['experiment'].update(batch=key, size=len(configs))
            cfg['config_sha256'] = digest(cfg)
            tid = uuid.uuid4().hex[:16]
            ids.append(tid)
            db.execute(
                "INSERT INTO tasks(id,kind,status,config,created,updated) VALUES(?,'backtest','queued',?,?,?)",
                (tid, store.dump(cfg), time.time(), time.time()),
            )
        db.execute("INSERT INTO meta VALUES(?,?)", (token, store.dump(ids)))
    return dict(ids=ids, digest=key)


PHASES = ('train', 'validation', 'test')


def grid_width(items):
    """旧批次缺少网格宽度，只有冻结序号和阶段能唯一确定宽度时才允许排名。"""
    first = items[0]['experiment']
    if 'width' in first:
        return first['width']
    candidates = [
        width
        for width in (2, 3, 4)
        if first['size'] in (3 * width, 6 * width)
        and all(
            e['sequence'] // width == (e['fold'] - 1) * 3 + PHASES.index(e['phase'])
            for e in (row['experiment'] for row in items)
        )
    ]
    return candidates[0] if len(candidates) == 1 else None


def reason(row):
    if not row or not row.get('quotes') or not row.get('pnl'):
        return '缺记录、行情或有效结果'
    if not row['pnl']['volume']:
        return '零成交'
    if row['pnl']['net'] is None:
        return '净额未知'
    return ''


def assess(subset, phases, width, fold):
    """先锁定本轮训练组，后续阶段只评价该组，不能另选替代组。"""
    train = phases.get('train', {})
    status = {}
    winner = None
    scores = {}
    complete = True
    for index, name in enumerate(PHASES):
        stage = phases.get(name, {})
        rows = [r for r in subset if r['experiment']['phase'] == name]
        start = ((fold - 1) * 3 + index) * (width or 0)
        valid_grid = (
            width
            and len(stage) == width
            and len(rows) == width
            and {r['experiment']['sequence'] for r in rows} == set(range(start, start + width))
            and stage.keys() == train.keys()
        )
        mixed = len({r['quotes'] for r in rows if r.get('quotes')}) > 1
        issues = [issue for r in rows if (issue := reason(r))]
        complete = bool(complete and valid_grid and not mixed and not issues)
        if mixed:
            message = '行情轨迹不一致'
        elif len(rows) != len(stage):
            message = '参数组重复'
        elif name == 'train':
            message = '训练参数组不完整' if not valid_grid else next(iter(issues), '')
            if not message:
                winner = max(train, key=lambda k: train[k]['pnl']['net'])
        elif winner is None:
            message = '未选出训练组'
        else:
            message = reason(stage.get(winner))
        scores[name] = None if message else stage[winner]['pnl']['net']
        status[name] = message or ('优选组可评，其他组有缺项' if issues or not valid_grid else '已评价')
    return dict(complete=complete, ranked=winner is not None, phase_status=status, scores=scores)


def compare(rows, *, legacy=False):
    groups = {}
    for row in rows:
        exp = row['experiment']
        if exp:
            groups.setdefault(exp['batch'], []).append(row)
    folds = []
    for batch, items in groups.items():
        for fold in sorted({r['experiment']['fold'] for r in items}):
            subset = sorted(
                (r for r in items if r['experiment']['fold'] == fold),
                key=lambda r: r['experiment']['sequence'],
            )
            phases = {}
            for r in subset:
                e = r['experiment']
                phases.setdefault(e['phase'], {})[digest(e['values'])] = r
            net = {k: v.get('pnl', {}).get('net') for k, v in phases.get('train', {}).items()}
            entry = dict(batch=batch, fold=fold)
            if legacy:
                # 仅供旧版研究归档原样重算。
                ok = len(items) == items[0]['experiment']['size'] and all(
                    len({r['quotes'] for r in phase.values()}) == 1
                    and all(
                        r['quotes'] and r.get('pnl', {}).get('net') is not None and r['pnl']['volume']
                        for r in phase.values()
                    )
                    for phase in phases.values()
                )
                entry['complete'] = ok
            else:
                entry.update(assess(subset, phases, grid_width(items), fold))
                ok = entry['ranked']
            if ok:
                winner = max(net, key=net.get)
                sensitivity = []
                for key in sorted(phases['train'][winner]['experiment']['values']):
                    levels = {}
                    for k, cell in phases['train'].items():
                        level = cell['experiment']['values'][key]
                        levels.setdefault(level, []).append(net[k])
                    previous = None
                    for level, scores in sorted(levels.items()):
                        mean = sum(scores) / len(scores)
                        sensitivity.append(
                            dict(
                                parameter=key,
                                level=level,
                                count=len(scores),
                                mean=mean,
                                delta=None if previous is None else mean - previous,
                            )
                        )
                        previous = mean
                entry.update(
                    sensitivity=sensitivity,
                    values=phases['train'][winner]['experiment']['values'],
                    spread=max(net.values()) - min(net.values()),
                )
                if legacy:
                    entry['scores'] = {k: p[winner]['pnl']['net'] for k, p in phases.items()}
            folds.append(entry)
    return folds
