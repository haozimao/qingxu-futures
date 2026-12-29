# 独立启停脚本：核对进程身份、协调撤单停机，并保留账户持仓。
"""Independent Windows lifecycle control; only controls this platform's PID."""

import argparse
import json
import os
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

import httpx
import psutil

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / '.local'
LOCAL.mkdir(exist_ok=True)
PIDFILE = LOCAL / 'server.json'
PORT = int(os.environ.get('QUANT_PORT', '8765'))
BASE = f'http://127.0.0.1:{PORT}'


# 按命令行和创建时间识别本平台进程，避免误停其他程序。
def owned():
    if not PIDFILE.exists():
        return None
    try:
        info = json.loads(PIDFILE.read_text(encoding='utf-8'))
        p = psutil.Process(info['pid'])
        if abs(p.create_time() - info['created']) > 0.1 or 'app.serve' not in p.cmdline():
            return None
        return p
    except (ValueError, KeyError, psutil.Error):
        return None


# 仅首次设置时把一次性令牌附到本机启动链接。
def setup_link():
    token = LOCAL / 'setup.token'
    return BASE + ('/#setup=' + token.read_text(encoding='utf-8') if token.exists() else '')


# 复用已运行的平台；端口被其他程序占用时拒绝覆盖。
def start(open_browser=True):
    if owned():
        print('系统已运行：' + BASE)
        if open_browser:
            webbrowser.open(setup_link())
        return 0
    python = ROOT / '.venv' / 'Scripts' / 'python.exe'
    if not python.exists() or not (ROOT / 'web' / 'dist' / 'index.html').exists():
        print('环境或网页构建缺失，请先运行 scripts/install.ps1。')
        return 1
    # Do not replace an unrelated listener.
    import socket

    with socket.socket() as sock:
        try:
            sock.bind(('0.0.0.0', PORT))
        except OSError:
            print(f'端口 {PORT} 已被其他程序占用，未启动第二个实例。')
            return 1
    env = os.environ.copy()
    env['PYTHONIOENCODING'] = 'utf-8'
    with (LOCAL / 'server.log').open('a', encoding='utf-8') as log:
        p = subprocess.Popen(
            [str(python), '-u', '-m', 'app.serve'],
            cwd=ROOT,
            stdout=log,
            stderr=log,
            env=env,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    PIDFILE.write_text(
        json.dumps({'pid': p.pid, 'created': psutil.Process(p.pid).create_time(), 'port': PORT}),
        encoding='utf-8',
    )
    with httpx.Client(trust_env=False, timeout=2) as client:
        for _ in range(60):
            if p.poll() is not None:
                print('系统启动失败，请查看 .local/server.log。')
                return 1
            try:
                r = client.get(BASE + '/api/health')
                if r.status_code == 200 and r.json().get('app') == 'qingxu':
                    print('系统已启动：' + BASE)
                    for _, entries in psutil.net_if_addrs().items():
                        for entry in entries:
                            if (
                                os.environ.get('QUANT_LAN_READONLY') == '1'
                                and entry.family == socket.AF_INET
                                and entry.address.startswith(('10.', '192.168.', '172.'))
                            ):
                                print(f'健康探测：http://{entry.address}:{PORT}/api/health')
                    if open_browser:
                        webbrowser.open(setup_link())
                    return 0
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
    print('系统启动超时，请检查 .local/server.log。')
    return 1


# 通过本机控制接口优雅停机，输出模拟和实盘最后同步的持仓快照。
def stop():
    p = owned()
    if not p:
        print('系统当前未运行。')
        return 0
    info = json.loads(PIDFILE.read_text(encoding='utf-8'))
    base = f'http://127.0.0.1:{info["port"]}'
    tokenfile = LOCAL / 'control.token'
    if not tokenfile.exists():
        print('缺少本机控制令牌，未强制结束进程。请检查平台日志。')
        return 1
    try:
        with httpx.Client(trust_env=False, timeout=5) as client:
            r = client.post(
                base + '/api/internal/shutdown',
                headers={'X-Control-Token': tokenfile.read_text(encoding='utf-8'), 'X-Quant-Request': '1'},
            )
            r.raise_for_status()
        print('正在停止任务并撤销本策略挂单；模拟及实盘账户持仓均将保留……')
        p.wait(timeout=55)
    except (httpx.HTTPError, psutil.TimeoutExpired):
        print('停止未确认，未强制关闭。请检查日志及快期账户的委托、持仓。')
        return 1
    PIDFILE.unlink(missing_ok=True)
    sys.path.insert(0, str(ROOT))
    from app import store

    store.init()
    print('系统已停止。以下为停止时最后同步的账户快照，请以交易客户端为准。')
    for key, label in (('broker_last_account', '快期模拟'), ('live_broker_last_account', '期货实盘')):
        b = store.meta(key, {})
        if not b:
            print(label + '：本次没有可用账户快照。')
            continue
        positions = b.get('positions', [])
        print(label + '剩余持仓：' + str(len(positions)) + ' 个合约。')
        for row in positions:
            print(
                row['exchange_id'] + '.' + row['instrument_id'],
                '多头',
                row['pos_long'],
                '空头',
                row['pos_short'],
            )
    attention = store.rows(
        "SELECT t.id,t.error FROM tasks t LEFT JOIN task_records r ON r.task_id=t.id WHERE t.status IN ('needs_attention','interrupted') AND COALESCE(r.reviewed_at,0)=0"
    )
    if attention:
        print('存在需要核对的运行记录，请在快期检查未完成委托。')
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['start', 'stop', 'status'])
    parser.add_argument('--no-browser', action='store_true')
    args = parser.parse_args()
    if args.action == 'status':
        print('running' if owned() else 'stopped')
    else:
        raise SystemExit(start(not args.no_browser) if args.action == 'start' else stop())
