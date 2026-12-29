"""独立盘后结算工具：同步查询在独立限时进程，不进入策略事件循环。"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def inspect_file(path):
    """已有结算单只做格式完整性摘要，不猜测字段、不把未知费用当作0。"""
    raw = Path(path).read_bytes()
    from app.adapters.tqsdk.statements import decode

    encoding, text = decode(raw)
    if not text.strip():
        raise ValueError('结算单为空')
    from tqsdk.lib import parse_settlement_info

    try:
        parsed = parse_settlement_info(text)
        account = parsed.get('account', {})
        parsed_summary = {
            'status': 'parsed',
            'trades': len(parsed.get('trades', [])),
            'positions': len(parsed.get('positions', [])),
            'unknown_account_fields': sum(value is None for value in account.values()),
        }
    except Exception:
        parsed_summary = {
            'status': 'unrecognized',
            'message': '官方解析器未能识别，保留原文件，不推断费用或权益',
        }
    return {
        'encoding': encoding,
        'lines': len(text.splitlines()),
        'sha256': hashlib.sha256(raw).hexdigest(),
        'sdk_parser': parsed_summary,
        'financial_fields': '尚未结构化核实，原文以柜台结算单为准',
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--file')
    parser.add_argument('--compare-day', help='与本地实盘观察核对后追加留档，须同时指定 --file')
    parser.add_argument('--query-date')
    parser.add_argument('--output')
    parser.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.compare_day:
        if not args.file or args.query_date or args.output or args.worker:
            parser.error('离线核对只接受 --file 和 --compare-day')
        from app import store
        from app.statement_check import compare_file

        try:
            report = compare_file(
                store.meta('live_profile', {}).get('identity'), args.compare_day, Path(args.file).read_bytes()
            )
        except ValueError:
            raise SystemExit("请核对文件格式、实盘账户与交易日观察") from None
        print(json.dumps(report, ensure_ascii=False))
        return
    if args.file:
        print(json.dumps(inspect_file(args.file), ensure_ascii=False))
        return
    if not args.query_date or not args.output:
        parser.error('填写--file，或同时填写--query-date YYYY-MM-DD和--output')
    day = datetime.strptime(args.query_date, '%Y-%m-%d').date()
    if day >= datetime.now().date():
        raise SystemExit('只查询已结束日期的结算单')
    from app.adapters.tqsdk.capabilities import require_production

    require_production()
    from app import store
    from app.secrets import LIVE_FILE

    if not LIVE_FILE.exists():
        raise SystemExit('本机未配置实盘账户，请在平台中配置；不要在命令或聊天中传密码')
    if store.active_count('live'):
        raise SystemExit('有活动实盘任务，本工具暂不查询')
    output = Path(args.output).resolve()
    if output.exists():
        raise SystemExit('输出文件已存在，请换文件名')
    if args.worker:
        from app.adapters.tianqin import Gateway

        gateway = Gateway('live')
        try:
            text = gateway.api.get_settlement_info(trading_day=int(day.strftime('%Y%m%d')))
            if not isinstance(text, str) or not text.strip():
                raise ValueError('柜台未返回有效结算单')
            with output.open('x', encoding='utf-8') as file:
                file.write(text)
        finally:
            gateway.close()
        return
    env = {key: value for key, value in os.environ.items() if not key.startswith('TQ_')}
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        '--query-date',
        args.query_date,
        '--output',
        str(output),
        '--worker',
    ]
    process = subprocess.Popen(
        command,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    try:
        if process.wait(timeout=45):
            raise SystemExit('独立结算查询失败，未启动交易，请核对账户权限和日志')
    except subprocess.TimeoutExpired:
        # Windows虚拟环境可能有解释器子进程，不能只结束外层启动器。
        try:
            parent = psutil.Process(process.pid)
            if '--worker' in parent.cmdline() and str(Path(__file__).resolve()) in parent.cmdline():
                children = parent.children(recursive=True)
                for child in reversed(children):
                    try:
                        child.kill()
                    except psutil.NoSuchProcess:
                        pass
                parent.kill()
                psutil.wait_procs(children + [parent], timeout=3)
        except psutil.NoSuchProcess:
            pass
        raise SystemExit('独立结算查询超过45秒，已结束本次查询进程树；未启动交易')
    print(json.dumps(inspect_file(output), ensure_ascii=False))


if __name__ == '__main__':
    main()
