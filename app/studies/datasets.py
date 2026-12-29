"""冻结采集条件和原始行，按本机首次可见时间回看，不向过去填入新修订值。"""

from datetime import date, datetime, timedelta, timezone
from importlib.metadata import version
from math import isfinite
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .attribution import digest


class Query(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    kind: Literal['main', 'watch', 'scenario', 'bars', 'ticks', 'settlement', 'ranking', 'edb']
    symbol: str = Field(pattern=r'^(SHFE|DCE|CZCE|INE|GFEX|CFFEX)\.[a-zA-Z]{1,4}[0-9]{3,4}$')
    start: date | None = None
    end: date | None = None
    period: int = Field(default=60, ge=1, le=86400)
    window: int = Field(default=20, ge=2, le=500)
    days: int = Field(default=10, ge=1, le=200)
    seconds: int = Field(default=10, ge=0, le=3600)
    indicator: int = Field(default=0, ge=0)
    unit: str = ''
    ranking: Literal['LONG', 'SHORT', 'VOLUME'] = 'VOLUME'
    direction: Literal['BUY', 'SELL'] = 'BUY'
    offset: Literal['OPEN', 'CLOSE', 'CLOSETODAY'] = 'OPEN'
    price: float = Field(default=0, ge=0)
    volume: int = Field(default=1, ge=1)
    rate: float = Field(default=0.12, gt=0, le=1)
    raised: float = Field(default=0.18, gt=0, le=1)
    capital: float = Field(default=100000, gt=0)

    def check(self):
        if self.kind in ('edb', 'bars', 'ticks') and (
            not self.start or not self.end or self.end < self.start or self.end >= date.today()
        ):
            raise ValueError("请指定已结束的历史区间")
        if self.kind == 'edb' and (not self.indicator or not self.unit.strip()):
            raise ValueError('EDB 需要指标编号和单位')
        if self.kind == 'scenario' and (not self.price or self.rate > self.raised):
            raise ValueError('请核对试算价格和压力保证金率')


def freeze(req, rows, stamp, source):
    data = dict(
        schema=1,
        source=source,
        sdk=version('tqsdk'),
        request=req.model_dump(mode='json'),
        visible=float(stamp),
        rows=rows,
    )
    return dict(data, sha256=digest(data))


class Dataset(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    schema_version: Literal[1] = Field(alias='schema')
    source: str
    sdk: str
    request: Query
    visible: float
    rows: list[dict]
    sha256: str


class Review(BaseModel):
    snapshots: list[str] = Field(min_length=1, max_length=20)
    as_of: float = Field(gt=0, allow_inf_nan=False)


def trading_date(row):
    value = row.get('datetime', row.get('date'))
    try:
        if isinstance(value, int) and value >= 10**17:
            return datetime.fromtimestamp(value // 10**9, timezone(timedelta(hours=8))).date()
        return date.fromisoformat(str(value)[:10])
    except (ValueError, OverflowError, OSError):
        return None


def valid_price(value):
    return type(value) in (float, int) and 0 < value < 10**15 and isfinite(value)


def daily_closes(history):
    closes = {}
    for group in history.values():
        snap = group[-1]
        req = snap.request
        if req.kind != 'bars' or req.period != 86400:
            continue
        for row in snap.rows:
            day = trading_date(row)
            if day and row.get('symbol', req.symbol) == req.symbol and valid_price(row.get('close')):
                closes.setdefault((snap.source, req.symbol, day), set()).add(row['close'])
    return closes


def compare_close(item, row, closes):
    symbol = item.request.symbol
    prices = closes.get((item.source, symbol, trading_date(row)), set())
    close = delta = None
    if row.get('symbol', symbol) != symbol:
        status = '合约不符'
    elif not valid_price(row.get('settlement')):
        status = '缺结算价'
    elif not prices:
        status = '无匹配日线'
    elif len(prices) > 1:
        status = '收盘价冲突'
    else:
        status = '已匹配'
        close = next(iter(prices))
        delta = round(row['settlement'] - close, 10)
    return {**row, '核对': status, '日收盘': close, '结算减收盘': delta}


def review(request):
    history = {}
    for snap in sorted(
        (Dataset.model_validate_json(text) for text in request.snapshots), key=lambda s: s.visible
    ):
        if digest(snap.model_dump(mode='json', by_alias=True, exclude={'sha256'})) != snap.sha256:
            raise ValueError('文件摘要不匹配')
        if snap.visible > request.as_of:
            continue
        req = snap.request
        key = (
            req.kind,
            req.symbol,
            req.ranking,
            req.indicator,
            req.period,
            req.window,
            req.unit,
            snap.source,
        )
        group = history.setdefault(key, [])
        if group and group[-1].visible == snap.visible:
            if group[-1].sha256 != snap.sha256:
                raise ValueError('同组快照可见时间相同但内容不同，请核对采集记录后分别导入')
            continue
        group.append(snap)
    closes = daily_closes(history)
    reports = []
    for group in history.values():
        item = group[-1]
        req = item.request
        rows = item.rows
        hashes = [s.sha256 for s in group]
        revisions = []
        seen = {}
        if req.kind in ('settlement', 'ranking', 'edb', 'bars', 'main'):
            for snap in group:
                current = {}
                for row in snap.rows:
                    stamp = row.get('date', row.get('datetime'))
                    if stamp is None:
                        continue
                    identity = (stamp, row.get('broker'), row.get('symbol', req.symbol))
                    current.setdefault(identity, {})[digest(row)] = row
                for identity, versions in current.items():
                    previous = seen.get(identity)
                    value = next(iter(versions.values())) if len(versions) == 1 else None
                    if previous is not None and value is not None and previous != value:
                        revisions.append(
                            dict(time=identity[0], visible=snap.visible, before=previous, after=value)
                        )
                    seen[identity] = value
        changes = []
        last = None
        if req.kind in ('watch', 'main'):
            timeline = rows if req.kind == 'main' else [r for s in group for r in s.rows]
            for row in timeline:
                name = row.get('underlying')
                if last and name and name != last:
                    changes.append(dict(old=last, new=name, time=row.get('date', row.get('received'))))
                last = name
        times = [r.get('datetime', r.get('date')) for r in rows]
        numeric = [t for t in times if isinstance(t, int)]
        gaps = (
            sum(1 for a, b in zip(numeric, numeric[1:]) if b - a > req.period * 1e9)
            if req.kind == "bars"
            else None
        )
        state = 'ready' if rows else 'empty'
        if rows and req.kind == 'watch':
            r = rows[-1]
            if not r.get('connected'):
                state = 'disconnected'
            elif request.as_of - item.visible > 10 or r.get('calendar') == 'stale':
                state = 'stale'
            elif r.get('permission') != 'available':
                state = 'permission'
            else:
                state = r['status']
        reports.append(
            dict(
                kind=req.kind,
                symbol=req.symbol,
                source=item.source,
                visible=item.visible,
                sdk=item.sdk,
                hashes=hashes,
                revision_count=len(revisions),
                revisions=revisions[-20:],
                state=state,
                changes=changes,
                count=len(rows),
                duplicates=len(rows) - len({digest(r) for r in rows}),
                missing=sum(v is None for r in rows for v in r.values()),
                intervals=gaps,
                request=req.model_dump(mode='json'),
                first=next(iter(times), None),
                last=times[-1] if rows else None,
                sample=[compare_close(item, row, closes) for row in rows[-20:]]
                if req.kind == 'settlement'
                else rows[-20:],
            )
        )
    return reports
