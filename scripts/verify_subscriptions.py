"""短时真实SDK只读容量验证：重复原生订阅应复用，结束关闭会话，不发交易。"""

import json
import os
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
source = '''"""原生订阅只读压力验证，不下单"""
import time
from tqsdk import TqApi,TqAuth,TqKq
SYMBOL="SHFE.ag2702"
with TqApi(TqKq(),auth=TqAuth("快期账户","快期密码")) as api:
    first=api.get_kline_serial(SYMBOL,60,data_length=200)
    second=api.get_kline_serial(SYMBOL,900,data_length=200)
    ticks=api.get_tick_serial(SYMBOL,data_length=200)
    deadline=time.monotonic()+90
    count=0
    while time.monotonic()<deadline:
        assert api.get_kline_serial(SYMBOL,60,data_length=200) is first
        assert api.get_kline_serial(SYMBOL,900,data_length=200) is second
        assert api.get_tick_serial(SYMBOL,data_length=200) is ticks
        api.wait_update(deadline=time.time()+0.25)
        count+=1
    print("原生重复订阅已复用，循环次数",count)
'''


def main():
    """仅在明确调用时准备隔离目录并启动只读验证。"""
    folder = ROOT / '.local/subscription-verification' / time.strftime('%Y%m%d-%H%M%S')
    folder.mkdir(parents=True)
    os.environ['QUANT_DATA_DIR'] = str(folder)
    sys.path.insert(0, str(ROOT))
    from app import observability as obs
    from app import registry, runtime_health, store
    from app.adapters.native_strategy import run

    private = folder / 'private'
    private.mkdir()
    runtime_health.LOCAL = private
    obs.LOG_DIR = private / 'logs'
    store.init()
    tid = uuid.uuid4().hex[:16]
    config = {
        'symbol': 'SHFE.ag2702',
        'bar_seconds': 60,
        'params': {},
        'snapshot': {'source': source, 'spec': registry.inspect_source(source)},
    }
    with store.connection() as db:
        db.execute(
            'INSERT INTO tasks(id,kind,status,config,created,updated) VALUES(?,?,?,?,?,?)',
            (tid, 'simulation', 'running', store.dump(config), time.time(), time.time()),
        )
    started = time.monotonic()
    run(tid)
    task = store.task(tid)
    result = task['result']
    assert (
        task['status'] == 'stopped' and result['trade_count'] == 0 and result['subscriptions']['serials'] == 3
    ), (task['status'], task['error'])
    summary = {
        'kind': 'TqKq read only',
        'seconds': round(time.monotonic() - started, 1),
        'serials': 3,
        'requested_rows': result['subscriptions']['requested_rows'],
        'same_objects_reused': True,
        'sdk_session_closed': True,
        'trade_count': 0,
        'live_orders': 0,
    }
    (ROOT / 'data/verification/subscription-live-reuse.json').write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8'
    )
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == '__main__':
    main()
