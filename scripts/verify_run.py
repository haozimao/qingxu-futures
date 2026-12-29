# 独立结果核对：按成交方向、手数、手续费和合约乘数重算权益。
"""Independent execution/cost/equity reconciliation for fixed-contract backtests."""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import store


# 按交易记录独立复算结果，不能仅依赖 SDK 汇总统计。
def verify(tid):
    task = store.task(tid)
    assert task and task['status'] == 'completed'
    r = task['result']
    c = task['config']
    multiplier = r['quote']['volume_multiple']
    cash = c['balance']
    net = 0
    fees = 0
    long_position = 0
    short_position = 0
    for t in sorted(r['trades'], key=lambda t: t['trade_date_time']):
        sign = 1 if t['direction'] == 'BUY' else -1
        net += sign * t['volume']
        if t['offset'] == 'OPEN':
            if sign == 1:
                long_position += t['volume']
            else:
                short_position += t['volume']
        elif sign == 1:
            short_position -= t['volume']
        else:
            long_position -= t['volume']
        assert long_position >= 0 and short_position >= 0
        assert not (long_position and short_position), 'unexpected hedged position'
        assert net == long_position - short_position
        cash -= sign * t['price'] * t['volume'] * multiplier + t['commission']
        fees += t['commission']
    equity = cash + net * r['quote']['last_price'] * multiplier
    assert abs(equity - r['account']['balance']) < 0.01, (equity, r['account']['balance'])
    assert abs(fees - r['statistics']['commission']) < 0.01
    assert abs(fees - sum(t['volume'] for t in r['trades']) * c['commission']) < 0.01
    assert net == r['position']['net']
    print('PASS', tid, 'trades', len(r['trades']), 'fees', fees, 'ending_equity', equity, 'position', net)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('task_id')
    args = parser.parse_args()
    verify(args.task_id)
