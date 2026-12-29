"""将结算数据与当日账户观察比对，只追加脱敏差异，不操作风险占用。"""

import hashlib
import json
import time
from collections import Counter

from . import store
from .adapters.tqsdk.statements import parse
from .ledger import Ledger


def projection(snapshot):
    return {
        name: [{key: row.get(key) for key in fields.split()} for row in snapshot[name]]
        for name, fields in [
            ("trades", "instrument_id exchange_trade_id direction offset volume price commission"),
            ("positions", "instrument_id pos_long pos_short"),
        ]
    }


def differences(actual, observed):
    """成交按合约和交易所成交号关联。重复或缺少编号时不猜测对应关系。"""
    rows = []
    for section, fields in (
        ("trades", ("direction", "offset", "price", "volume", "commission")),
        ("positions", ("pos_long", "pos_short")),
    ):
        left, right = actual[section], observed.get(section)
        if left is None or right is None:
            rows.append(dict(section=section, field="missing"))
            continue

        def key(row):
            return row["instrument_id"], row.get("exchange_trade_id", "position") or ""

        counts = Counter(map(key, left)) | Counter(map(key, right))
        a, b = ({key(row): row for row in group} for group in (left, right))
        for pair, count in sorted(counts.items()):
            name, tid = pair
            ref = dict(section=section, instrument=name, trade=tid)
            if count != 1 or not tid:
                rows.append(dict(ref, field="ambiguous"))
            elif pair not in a or pair not in b:
                rows.append(dict(ref, field="platform_only" if pair in b else "statement_only"))
            else:
                for field in fields:
                    x, y = a[pair][field], b[pair][field]
                    if x is None or y is None or x != y:
                        rows.append(dict(ref, field=field, statement=x, baseline=y))
    return rows


def compare_file(identity, day, raw):
    if len(raw) > 1048576:
        raise ValueError('文件过大')
    profile = store.meta('live_profile', {})
    if not identity or profile.get("identity") != identity:
        raise ValueError("账户已改变")
    data = parse(raw, day, profile)
    book = Ledger("live", identity)
    key = "statement:" + identity + ":" + day + ":" + data['sha256']
    with book.connect() as db:
        observation = db.execute(
            "SELECT summary FROM settlements WHERE kind='live' AND account_key=? AND day=?", (identity, day)
        ).fetchone()
        if not observation:
            raise ValueError("没有当日观察")
        base = json.loads(observation[0])
        detail = base.pop('detail', {})
        actual = data['funds']
        for section, field, columns in (
            ("trades", "volume", ("volume",)),
            ("positions", "gross", ("pos_long", "pos_short")),
        ):
            group = data[section]
            values = [r[c] for r in (group or []) for c in columns]
            actual[field] = None if group is None or None in values else sum(values)
        diffs = {
            k: None if v is None or base.get(k) is None else round(v - base[k], 2) for k, v in actual.items()
        }
        issues = differences(data, detail)
        report = dict(
            day=day,
            sha256=data['sha256'],
            encoding=data['encoding'],
            observed=base['observed'],
            statement=actual,
            baseline=base,
            differences=diffs,
            issues=issues[:100],
            issue_count=len(issues),
            observation_sha256=hashlib.sha256(observation[0].encode()).hexdigest(),
        )
        db.execute("BEGIN IMMEDIATE")
        old = db.execute("SELECT data FROM audit WHERE event_key=?", (key,)).fetchone()
        if old:
            return dict(json.loads(old[0]), duplicate=True)
        revision = (
            db.execute(
                "SELECT count(*) FROM audit WHERE event_key LIKE ?",
                ("statement:" + identity + ":" + day + ":%",),
            ).fetchone()[0]
            + 1
        )
        report["revision"] = revision
        db.execute(
            "INSERT INTO audit(event_key,created,kind,account_key,task_id,order_id,symbol,event_type,data) VALUES(?,?,'live',?,'','','','FILE_CHECK',?)",
            (key, time.time(), identity, json.dumps(report, ensure_ascii=False, allow_nan=False)),
        )
    return report
