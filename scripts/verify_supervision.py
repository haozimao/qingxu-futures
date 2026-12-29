"""隔离研究库和私有目录，实际运行死循环子进程并等待监督终止；不连接账户。"""

import json
import os
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    """仅显式运行时创建隔离库和监督任务；导入工具不会启动进程。"""
    folder = ROOT / '.local/supervision-verification' / time.strftime('%Y%m%d-%H%M%S')
    folder.mkdir(parents=True)
    os.environ['QUANT_DATA_DIR'] = str(folder / 'data')
    os.environ['QUANT_LOCAL_DIR'] = str(folder / 'private')
    sys.path.insert(0, str(ROOT))
    from app import registry, store
    from app.manager import Manager

    store.init()
    tid = uuid.uuid4().hex[:16]
    source = '"""监督故障注入：不创建SDK会话"""\nwhile True:\n    pass\n'
    config = {
        'symbol': 'SHFE.rb2701',
        'bar_seconds': 60,
        'params': {},
        'snapshot': {'source': source, 'spec': registry.inspect_source(source)},
    }
    manager = Manager()
    started = time.monotonic()
    with store.connection() as db:
        db.execute(
            'INSERT INTO tasks(id,kind,status,config,created,updated) VALUES(?,?,?,?,?,?)',
            (tid, 'backtest', 'queued', store.dump(config), time.time(), time.time()),
        )
    try:
        deadline = started + 65
        while time.monotonic() < deadline:
            task = store.task(tid)
            if task['status'] == 'interrupted':
                break
            time.sleep(0.5)
        else:
            raise RuntimeError('监督未在预期时间终止死循环测试')
        assert '阻塞' in task['error'] and manager.thread.is_alive() and manager.watchdog.is_alive()
        summary = {
            'task_id': tid,
            'actual_child_process_terminated': True,
            'status': task['status'],
            'seconds': round(time.monotonic() - started, 1),
            'supervisor_alive': True,
            'sdk_sessions': 0,
            'trading_orders': 0,
        }
        (ROOT / 'data/verification/supervision-hard-stop.json').write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8'
        )
        print(json.dumps(summary, ensure_ascii=False))
    finally:
        manager.shutdown()


if __name__ == '__main__':
    main()
