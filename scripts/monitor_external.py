"""可复制到另一台设备的独立健康探测；不含凭据，仅在探测机输出告警和恢复事件。"""

import argparse
import json
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import urlopen


def check(url):
    try:
        with urlopen(url, timeout=3) as response:
            body = json.loads(response.read(8192))
            ok = (
                isinstance(body, dict)
                and response.status == 200
                and body.get('app') == 'qingxu'
                and body.get('ok') is True
                and body.get('supervision') == 'healthy'
                and body.get('runtime') == 'healthy'
            )
            return {'time': time.time(), 'ok': ok, 'reason': 'healthy' if ok else 'degraded'}
    except (URLError, HTTPError, TimeoutError, ValueError, OSError):
        return {'time': time.time(), 'ok': False, 'reason': 'unreachable_or_degraded'}


class Alarm:
    """连续失败触发一次，首次恢复后重新布防。"""

    def __init__(self, threshold):
        self.threshold = threshold
        self.failures = 0

    def observe(self, state):
        previous = self.failures
        self.failures = 0 if state['ok'] else previous + 1
        event = 'sample'
        if self.failures == self.threshold:
            event = 'alarm'
        elif self.failures == 0 and previous >= self.threshold:
            event = 'recovered'
        return dict(state, event=event, failures=self.failures)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True)
    parser.add_argument('--interval', type=int, default=10)
    parser.add_argument('--failures', type=int, default=3)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    if args.interval < 3:
        parser.error('检查间隔至少3秒')
    if args.failures < 1:
        parser.error('失败次数至少1次')
    alarm = Alarm(1 if args.once else args.failures)
    while True:
        state = alarm.observe(check(args.url))
        if state['event'] == 'alarm':
            print('\a青序平台失联或业务异常，请立即核对主机及柜台', file=sys.stderr, flush=True)
        print(json.dumps(state), flush=True)
        if args.once:
            raise SystemExit(0 if state['ok'] else 1)
        time.sleep(args.interval)


if __name__ == '__main__':
    main()
