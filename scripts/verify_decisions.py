"""从已完成回测的导出 JSON 生成可审阅用例，或比对另一份结果。绝不执行策略源码。"""

import argparse
import json
from pathlib import Path


def contract(task):
    if task["kind"] != "backtest" or task["status"] != "completed":
        raise ValueError("仅接受已完成的回测")
    cfg, r = task['config'], task['result']
    stats = r.get('target_stats')
    if not stats or stats['calls'] != len(r['signals']):
        raise ValueError('缺少目标记录或已截断，无法完整比对')

    def project(rows, fields):
        return [[row.get(k) for k in fields.split()] for row in rows]

    a = r['research_assumptions']
    return {
        '条件': {
            k: cfg.get(k)
            for k in (
                'symbol',
                'bar_seconds',
                'start',
                'end',
                'balance',
                'commission',
                'params',
                'split_mode',
                'sdk_version',
            )
        },
        '依赖': cfg.get('binding', {}).get('dependencies'),
        'SDK': a.get('sdk'),
        '行情': a['quote_source'],
        '报价轨迹': [a.get('quote_points'), a.get('quote_sha256')],
        '订阅': project(a.get('requests', []), 'kind symbols seconds requested initial_valid'),
        '目标': project(r['signals'], 'time confirmed_at_quote target status changed inputs'),
        '委托': project(
            r['orders'],
            'direction offset advanced market volume_orign limit_price volume_left status is_error',
        ),
        '成交': project(r['trades'], 'trade_date_time direction offset price volume commission'),
        '持仓': {k: r['position'][k] for k in ('long', 'short')},
        '风控': dict(
            failed=stats['failed'],
            rejects=r.get('rejects'),
            locked=r.get('strategy_loss_locked'),
            conflict=r.get('conflict'),
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('result', type=Path)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--generate', type=Path)
    group.add_argument('--check', type=Path)
    args = parser.parse_args()
    actual = contract(json.loads(args.result.read_text(encoding='utf-8-sig')))
    if args.generate:
        with args.generate.open('x', encoding='utf8') as f:
            json.dump(actual, f, ensure_ascii=False, indent=2, allow_nan=False)
        print('已生成用例，请核对预期后再比较。')
        return
    expected = json.loads(args.check.read_text(encoding='utf-8-sig'))
    diff = sorted(
        k
        for k in actual.keys() | expected.keys()
        if k not in actual or k not in expected or actual[k] != expected[k]
    )
    for k in diff:
        a, b = expected.get(k), actual.get(k)
        suffix = ''
        if isinstance(a, list) and isinstance(b, list):
            first = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
            suffix = f'，首个差异在第 {first + 1} 条，预期 {len(a)} 条，实际 {len(b)} 条'
        print(f'{k}不同{suffix}')
    if diff:
        raise SystemExit(1)
    print('各项记录一致，未执行脚本。')


if __name__ == '__main__':
    main()
