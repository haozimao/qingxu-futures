"""用户主动执行的独立只读查询或本地样本封存。不注册交易任务，不写风险账本。"""

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.adapters.tianqin import Gateway
from app.adapters.tqsdk.feeds import fetch
from app.studies.datasets import Query, freeze


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("output", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--online', action='store_true')
    mode.add_argument('--rows', type=Path)
    args = parser.parse_args()
    req = Query.model_validate_json(args.request.read_text(encoding='utf-8-sig'))
    req.check()
    if args.output.exists():
        raise SystemExit('目标文件已存在')
    if args.rows:
        rows = json.loads(args.rows.read_text(encoding='utf-8-sig'))
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError('需提供记录数组')
    else:
        try:
            gateway = Gateway("simulation")
            try:
                rows = fetch(gateway, req)
            finally:
                gateway.close()
        except Exception:
            raise SystemExit('只读查询失败，未切换账户或写入数据，请核对权限和连接') from None
    data = freeze(req, rows, time.time(), 'local' if args.rows else 'TqSdk')
    text = json.dumps(data, ensure_ascii=False, allow_nan=False)
    with args.output.open('x', encoding='utf8') as f:
        f.write(text)
    print('已封存', len(rows), '行', data['sha256'])


if __name__ == '__main__':
    main()
