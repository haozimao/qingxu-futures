"""天勤参考页的独立启停入口，只管理自身进程，不启停青序或交易任务。"""

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

import httpx
import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
LOCAL = ROOT / '.local'
PIDFILE = LOCAL / 'native-gui.json'
STOPFILE = LOCAL / 'native-gui.stop'
URL = 'http://127.0.0.1:9876/'


def owned():
    """用创建时间和专用命令行识别参考页进程，避免误操作其他程序。"""
    try:
        data = json.loads(PIDFILE.read_text(encoding='utf-8'))
        process = psutil.Process(data['pid'])
        command = process.cmdline()
        if (
            abs(process.create_time() - data['created']) < 0.1
            and 'run' in command
            and any(Path(arg).name == 'native_gui.py' for arg in command)
        ):
            return process, data
    except (OSError, ValueError, KeyError, psutil.Error):
        pass
    return None


def start(open_browser=True, symbol='KQ.m@SHFE.rb'):
    """同一时刻只启动一个参考页，连续双击复用已有进程。"""
    LOCAL.mkdir(exist_ok=True)
    with (LOCAL / 'native-gui-start.lock').open('a+b') as lock:
        if os.name == 'nt':
            import msvcrt

            lock.seek(0, 2)
            if not lock.tell():
                lock.write(b'0')
                lock.flush()
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                print('天勤参考页正在启动，请稍候。')
                return 0
        return start_unlocked(open_browser, symbol)


def start_unlocked(open_browser=True, symbol='KQ.m@SHFE.rb'):
    existing = owned()
    if existing and existing[1].get('ready'):
        if open_browser:
            webbrowser.open(URL)
        print('天勤原生参考页：' + URL)
        return 0
    if not existing:
        with socket.socket() as probe:
            try:
                probe.bind(('127.0.0.1', 9876))
            except OSError:
                print('9876端口由其他程序占用，未覆盖。')
                return 1
        checked = subprocess.run(
            [sys.executable, str(ROOT / 'scripts/check_environment.py')], capture_output=True, text=True
        )
        if checked.returncode or json.loads(checked.stdout).get('status') != 'ready':
            print('项目Python环境检查失败，请运行 scripts/check_environment.py 查看。')
            return 1
        LOCAL.mkdir(exist_ok=True)
        STOPFILE.unlink(missing_ok=True)
        env = os.environ.copy()
        env['PYTHONIOENCODING'] = 'utf-8'
        env['QUANT_LOG_NAME'] = 'native-gui'
        with (LOCAL / 'native-gui.log').open('a', encoding='utf-8') as log:
            process = subprocess.Popen(
                [sys.executable, '-u', str(Path(__file__).resolve()), 'run', '--symbol', symbol],
                cwd=ROOT,
                env=env,
                stdout=log,
                stderr=log,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
    deadline = time.monotonic() + 45
    with httpx.Client(trust_env=False, timeout=1) as client:
        while time.monotonic() < deadline:
            current = owned()
            if current and current[1].get('ready'):
                try:
                    response = client.get(URL)
                    if response.status_code == 200 and 'tqsdk-python-web' in response.text:
                        if open_browser:
                            webbrowser.open(URL)
                        print('天勤原生参考页：' + URL)
                        print('独立运行，仅供行情参考。停止请双击“停止天勤参考.cmd”。')
                        return 0
                except httpx.HTTPError:
                    pass
            if not existing and process.poll() is not None:
                break
            time.sleep(0.25)
    print('参考页尚未就绪，请查看系统诊断中的 native-gui 日志；可使用停止脚本关闭。')
    return 1


def stop():
    current = owned()
    if not current:
        print('天勤参考页未运行。')
        return 0
    STOPFILE.write_text('stop', encoding='utf-8')
    try:
        current[0].wait(timeout=5)
    except psutil.TimeoutExpired:
        # 原生网页的SDK关闭可能等待浏览器连接；仅结束已核验身份的只读参考进程。
        # 该进程不运行策略、不报撤单；不触碰青序及其账户进程或浏览器进程。
        checked = owned()
        if checked and checked[0].pid == current[0].pid and checked[1]['created'] == current[1]['created']:
            try:
                checked[0].terminate()
                checked[0].wait(timeout=5)
            except psutil.NoSuchProcess:
                pass
            except psutil.TimeoutExpired:
                print('参考进程退出尚未确认，请检查 native-gui 日志。')
                return 1
    PIDFILE.unlink(missing_ok=True)
    STOPFILE.unlink(missing_ok=True)
    print('天勤参考页已停止，青序继续运行。')
    return 0


def run(symbol):
    os.environ.setdefault('QUANT_LOG_NAME', 'native-gui')
    from app import observability as obs
    from app.adapters.native_gui import serve

    obs.install_hooks()
    process = psutil.Process()
    state = {'pid': process.pid, 'created': process.create_time(), 'ready': False}
    PIDFILE.write_text(json.dumps(state), encoding='utf-8')

    def ready():
        state['ready'] = True
        PIDFILE.write_text(json.dumps(state), encoding='utf-8')
        obs.emit('INFO', 'NATIVE_GUI_READY', '天勤原生参考页已就绪，仅订阅行情，不执行交易')

    try:
        serve(STOPFILE.exists, ready, symbol)
        return 0
    except Exception as exc:
        obs.exception('NATIVE_GUI_FAILED', '天勤参考页运行失败，请检查网络、凭据或端口', exc)
        return 1
    finally:
        PIDFILE.unlink(missing_ok=True)
        obs.flush(0.5)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='独立天勤原生参考页')
    parser.add_argument('action', choices=['start', 'stop', 'run'])
    parser.add_argument('--no-browser', action='store_true')
    parser.add_argument('--symbol', default='KQ.m@SHFE.rb')
    args = parser.parse_args()
    raise SystemExit(
        run(args.symbol)
        if args.action == 'run'
        else stop()
        if args.action == 'stop'
        else start(not args.no_browser, args.symbol)
    )
