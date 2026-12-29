"""按候选版本和快期账户记录连接观察区间。只读汇总证据，不下发交易或发布指令。"""

import hashlib
import json
import uuid
from datetime import date, datetime
from importlib.metadata import version

from . import VERSION, futures, store

SDK = version("tqsdk")


def recent(snap, now):
    stamp = snap.get('updated_at')
    return type(stamp) in (float, int) and 0 <= now - stamp <= 10


def matched(diff):
    """手工与文件对账共用四项必填字段，布尔值不能代替金额或手数。"""
    return (
        isinstance(diff, dict)
        and {'balance', 'commission', 'volume', 'gross'} <= diff.keys()
        and all(type(x) in (float, int) and x == 0 for x in diff.values())
    )


class Observation:
    def __init__(self):
        self.day = None
        self.saved = 0

    def record(self, book, day, diff, now):
        if day != self.day:
            # 交易日回跳时保留先前的观察段和异常标记。
            self.session = uuid.uuid4().hex
            self.day = day
            self.saved = 0
            self.state = dict(first=now, last=now, count=0, gaps=0, night=False, issues=False)
        s = self.state
        interval = now - s['last']
        s['last'] = now
        s['count'] += 1
        hour = datetime.fromtimestamp(now, futures.SH).hour
        gap = interval > 10 or interval < 0
        issue = any(diff.values())
        night = hour >= 20 or hour < 3
        if gap:
            s['gaps'] += 1
        if (
            self.saved
            and 0 <= now - self.saved < 60
            and not gap
            and not (issue and not s["issues"])
            and not (night and not s["night"])
        ):
            return
        s["issues"] |= issue
        s["night"] |= night
        with book.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO candidate_sessions VALUES(?,?,?,?,?,?)",
                (book.account_key, VERSION, SDK, day, self.session, json.dumps(s)),
            )
        self.saved = now


def continuity(days, current):
    """逐日核验观察区间，只有日历明确标记的休市日才可跳过。"""
    calendar = store.simulation_calendar()
    missing, unknown, conflicts = [], [], []
    streak = longest = 0
    if days:
        first = date.fromisoformat(min(days))
        last = date.fromisoformat(max(days))
        if isinstance(current, str) and current:
            last = max(last, date.fromisoformat(current))
        for i in range(first.toordinal(), last.toordinal() + 1):
            day = date.fromordinal(i).isoformat()
            trading = calendar.get(day)
            if trading is True and day in days:
                streak += 1
                longest = max(longest, streak)
                continue
            if trading is False and day not in days:
                continue
            if trading is True:
                missing.append(day)
            elif trading is False:
                conflicts.append(day)
            else:
                unknown.append(day)
            streak = 0
    return dict(
        streak=streak,
        longest=longest,
        observation_missing=missing,
        calendar_missing=unknown,
        calendar_conflicts=conflicts,
    )


def report(book, snapshot):
    """只有当前账户当前版本的样本进入统计。同日多段观察不能算作多个交易日。"""
    with book.connect() as db:
        sessions = db.execute(
            "SELECT day,summary FROM candidate_sessions WHERE account_key=? AND version=? AND sdk=? ORDER BY day,session",
            (book.account_key, VERSION, SDK),
        ).fetchall()
        pending = db.execute(
            "SELECT COUNT(*) FROM pending_sync WHERE kind='simulation' AND account_key=?", (book.account_key,)
        ).fetchone()[0]
        checks = {
            json.loads(r[0])['day']: json.loads(r[0])
            for r in db.execute(
                "SELECT data FROM audit WHERE kind='simulation' AND account_key=? AND event_type='DAY_CHECK' ORDER BY seq",
                (book.account_key,),
            )
        }
        seen = {
            k: json.loads(v)['observed']
            for k, v in db.execute(
                "SELECT day,summary FROM settlements WHERE kind='simulation' AND account_key=?",
                (book.account_key,),
            )
        }
    days = {}
    for day, text in sessions:
        s = json.loads(text)
        row = days.setdefault(
            day,
            dict(first=s['first'], last=s['last'], sessions=0, samples=0, gaps=0, night=False, issues=False),
        )
        row['sessions'] += 1
        row['samples'] += s['count']
        row['gaps'] += s['gaps']
        row['first'] = min(row['first'], s['first'])
        row['last'] = max(row['last'], s['last'])
        row['issues'] |= s['issues']
        row['night'] |= s['night']
        check = checks.get(day, {})
        row['checked'] = (
            day in seen and check.get('observed') == seen[day] and matched(check.get('differences'))
        )
    tasks = store.rows(
        """SELECT id,status,json_extract(config,'$.symbol') AS symbol,json_extract(config,'$.config_sha256') AS config_digest,
        json_extract(config,'$.binding.bound_source') AS source_digest,json_extract(result,'$.research_assumptions.first_quote') AS first_quote,
        json_extract(result,'$.fault.code') AS fault,json_array_length(result,'$.recoveries') AS recoveries,created,updated FROM tasks WHERE kind='simulation' AND json_extract(config,'$.identity')=? AND json_extract(config,'$.app_version')=? AND json_extract(config,'$.sdk_version')=? ORDER BY created""",
        (book.account_key, VERSION, SDK),
    )
    state = snapshot.get('reconciliation') or {}
    current = state.get('day') if isinstance(state, dict) else None
    coverage = continuity(days, current)
    flags = []
    for flag, blocked in (
        ('days', len(days) < 10),
        ('continuity', coverage['streak'] < 10),
        ('night', not any(d['night'] for d in days.values())),
        ('gaps', any(d['sessions'] > 1 or d['gaps'] for d in days.values())),
        ('differences', any(d['issues'] or not d['checked'] for d in days.values())),
        ('pending', pending),
        (
            'tasks',
            not tasks
            or any(
                t['status'] != 'stopped'
                or not t['config_digest']
                or not t['source_digest']
                or not t['first_quote']
                for t in tasks
            ),
        ),
        (
            'current',
            not current
            or current != max(days, default=None)
            or state.get('halted') is not False
            or any(state.get(k) != [] for k in ('differences', 'external', 'incomplete')),
        ),
    ):
        if blocked:
            flags.append(flag)
    return dict(
        version=VERSION,
        sdk=SDK,
        scope='simulation',
        account=hashlib.sha256(book.account_key.encode()).hexdigest()[:12],
        observed_at=snapshot['updated_at'],
        days=days,
        continuity=coverage,
        pending=pending,
        tasks=tasks,
        flags=flags,
        manual_review_required=True,
    )
