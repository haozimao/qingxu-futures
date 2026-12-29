"""模拟归因只读已保存的天勤交易日历，按任务覆盖的上海时段筛选账户观察。"""

from datetime import date, datetime, timedelta
from functools import lru_cache

import pandas as pd

from .. import futures, store


def assign(tasks):
    """分别冻结各任务所涉交易日。休市窗口不产生收益，缺少日历时保留未知。"""
    flags = store.simulation_calendar()
    calendar = pd.DataFrame(dict(date=pd.to_datetime(list(flags)), trading=list(flags.values()))).sort_values(
        'date'
    )

    @lru_cache(maxsize=4096)
    def resolve(base, night):
        target = base + timedelta(days=3 if base.weekday() == 4 else 1) if night else base
        if base.isoformat() not in flags or (flags[base.isoformat()] and target.isoformat() not in flags):
            return None, base if base.isoformat() not in flags else target
        stamp = datetime.combine(base, datetime.min.time(), futures.SH).replace(hour=20 if night else 8)
        return futures.trading_day(calendar, stamp), None

    for task in tasks:
        start = datetime.fromtimestamp(task['created'], futures.SH)
        end = datetime.fromtimestamp(task['result'].get('updated_at', task['updated']), futures.SH)
        if end < start:
            raise ValueError('模拟任务结束时间早于开始时间，请核对记录')
        days, unknown = set(), set()
        for ordinal in range(start.date().toordinal(), end.date().toordinal() + 1):
            d = date.fromordinal(ordinal)
            first = start.hour if d == start.date() else 0
            last = end.hour if d == end.date() else 23
            for left, right, base, night in (
                (0, 3, d - timedelta(days=1), True),
                (8, 16, d, False),
                (20, 24, d, True),
            ):
                if first >= right or last < left:
                    continue
                day, missing = resolve(base, night)
                if missing:
                    unknown.add(missing.isoformat())
                if day:
                    days.add(day)
        task['day_scope'] = dict(days=sorted(days), calendar_missing=sorted(unknown))


def coverage(tasks, records):
    scopes = [task['day_scope'] for task in tasks]
    expected = {day for scope in scopes for day in scope['days']}
    return dict(
        calendar_missing=sorted({day for scope in scopes for day in scope['calendar_missing']}),
        observation_missing=sorted(expected - {row['day'] for row in records}),
        empty_tasks=[task['id'] for task in tasks if not task['day_scope']['days']],
    )
