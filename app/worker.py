"""后台入口：账户观察与目录查询独立于每份原生策略的运行进程。"""

import hashlib
import logging
import os
import sys
import time
import traceback

import psutil

from . import capabilities, faults, runtime_health, store
from . import observability as obs
from .adapters.tianqin import SDK_VERSION, Gateway
from .paths import RUNS
from .report_writer import ReportWriter

logger = logging.getLogger(__name__)
_export_warnings = {}


def log_failure(exc):
    """保留类型与代码位置，不记录SDK认证响应及局部变量。"""
    obs.exception('WORKER_EXCEPTION', '后台执行出现异常，请按日志栈位置排查', exc)
    if not os.environ.get('QUANT_LOG_NAME'):
        logger.error(
            '%s at %s',
            type(exc).__name__,
            ' -> '.join(
                f'{os.path.basename(f.filename)}:{f.lineno} ({f.name})'
                for f in traceback.extract_tb(exc.__traceback__)
            ),
        )


def parent_alive():
    pid = os.environ.get('QUANT_PARENT_PID')
    if not pid:
        return True
    try:
        parent = psutil.Process(int(pid))
        return (
            parent.is_running()
            and abs(parent.create_time() - float(os.environ['QUANT_PARENT_CREATED'])) < 0.1
        )
    except (psutil.Error, ValueError, KeyError):
        return False


def safe_error(exc):
    """错误分类给出处理方向，绝不回传可能含凭据的SDK原始异常。"""
    text = str(exc)
    user = [
        f for f in traceback.extract_tb(exc.__traceback__) if os.path.basename(f.filename) == 'strategy.py'
    ]
    location = f'策略第{user[-1].lineno}行：' if user else ''
    category = faults.classify(exc)
    if category['code'] in (
        'auth',
        'broker_login',
        'permission',
        'network',
        'binding',
        'binding_version',
        'sync',
        'fee_pending',
        'exit',
    ):
        return category['message'] + '；' + category['next_step']
    for words, message in (
        (
            ('专业版', '不支持查看交易状态', '权限', '购买'),
            '当前账户没有所需SDK功能或数据权限，请检查接口的免费版限制',
        ),
        (('认证失败', '登录失败', '不合法登录'), '认证或期货账户登录失败，请核对账户和柜台接入授权'),
        (('超时', 'timeout'), '运行或数据等待超时，请检查进度、网络与合约数据覆盖'),
    ):
        if any(word in text for word in words):
            return location + message
    if any(
        word in text
        for word in (
            '实盘凭据与账户资料',
            '本次策略亏损',
            '到期日未知',
            '开仓价格偏离',
            '对向活动委托',
            '委托价格',
            '连续拒单',
            '恢复核对失败',
            '该合约',
            '检测到',
            '停止未确认',
            '风控拦截',
            '交易账本',
            '脚本交易合约',
            '同一任务不能',
            '委托手数',
            '旧格式已停用',
            '均线周期',
            '日线周期',
            '通道周期',
            '手数须',
            '账户尚未',
        )
    ):
        return location + text[:400]
    return location + type(exc).__name__ + '：运行失败，请在系统诊断查看栈位置及连接状态'


def persist(task_id, result, **values):
    """数据库为权威结果，可选JSON文件被占用时不覆盖已保存的终态。"""
    store.update(task_id, result=result, **values)
    folder = RUNS / task_id
    folder.mkdir(exist_ok=True)
    temp = folder / 'result.tmp'
    try:
        temp.write_text(store.dump(result), encoding='utf-8')
        temp.replace(folder / 'result.json')
        _export_warnings.pop(task_id, None)
    except PermissionError:
        if time.monotonic() - _export_warnings.get(task_id, float('-inf')) >= 60:
            logger.warning('Result JSON mirror locked for task %s; database saved', task_id)
            _export_warnings[task_id] = time.monotonic()


def broker(kind='simulation'):
    """仅观察全账户和查询目录；不加载策略、不下单、不接管任何仓位。"""
    key = 'live_broker' if kind == 'live' else 'broker'
    profile = store.meta('live_profile', {}) if kind == 'live' else {}
    gateway, job, last_catalogue, last_save = None, None, 0, 0
    progress, writer = runtime_health.Progress(key), ReportWriter()
    failed = False
    try:
        store.put(key, {'state': 'connecting', 'updated_at': time.time()})
        progress.touch('connect', 90)
        gateway = Gateway(kind)
        if kind == 'live' and getattr(gateway, 'profile', profile) != profile:
            raise RuntimeError('观察账户配置发生变化，请重新连接')
        from .reconciliation import Observer

        observer = Observer(gateway, kind, writer.submit) if getattr(gateway, 'identity', None) else None
        from .secrets import FILE

        capability_state = capabilities.describe(
            gateway.auth, profile.get('key') or hashlib.sha256(FILE.read_bytes()).hexdigest()[:16]
        )
        obs.emit('INFO', 'BROKER_CONNECTED', '账户观察连接已建立，交易由独立原生策略进程执行', kind=kind)
        while (
            parent_alive()
            and not store.meta(key + '_stop', False)
            and not runtime_health.halt_path(key).exists()
        ):
            progress.touch('sdk_update', 10)
            gateway.tick()
            if writer.fault:
                raise RuntimeError('检测到账户展示数据写入失败')
            if job is not None and job.done():
                outcome = job.result()
                if outcome.get('error'):
                    writer.submit('contracts_state', {'state': 'failed', 'error': outcome['error']})
                else:
                    writer.submit(
                        'contracts',
                        {
                            'records': outcome['records'],
                            'updated_at': time.time(),
                            'source': 'TqSdk query_quotes / query_symbol_info',
                            'sdk_version': SDK_VERSION,
                        },
                    )
                    writer.submit('contracts_state', {'state': 'ready'})
                job = None
            if (
                kind == 'simulation'
                and job is None
                and (
                    not last_catalogue
                    or store.meta('contracts_requested', 0) > last_catalogue
                    or time.time() - last_catalogue > 86400
                )
            ):
                last_catalogue = time.time()
                job = gateway.start_catalogue()
            if time.time() - last_save >= 1:
                progress.touch('snapshot', 10)
                snap = gateway.snapshot()
                if observer and gateway.market_connected and gateway.trade_connected:
                    snap['reconciliation'] = observer.update(snap)
                writer.submit(
                    key,
                    {
                        'state': 'connected'
                        if gateway.market_connected and gateway.trade_connected
                        else 'reconnecting',
                        'account_type': 'TqAccount' if kind == 'live' else 'TqKq',
                        'account_key': profile.get('key'),
                        'identity': getattr(gateway, 'identity', None),
                        'capabilities': capability_state,
                        'connections': {
                            'market': gateway.market_connected,
                            'trade': gateway.trade_connected,
                            'events': gateway.connection_events,
                        },
                        'reason_code': 'connected'
                        if gateway.market_connected and gateway.trade_connected
                        else 'market_disconnected'
                        if not gateway.market_connected
                        else 'trade_disconnected',
                        'next_step': '连接中断时请核对网络和实际挂单持仓，不自动恢复旧策略',
                        'updated_at': time.time(),
                        **snap,
                    },
                )
                if job is not None:
                    writer.submit('contracts_state', gateway.catalogue_progress)
                last_save = time.time()
    except BaseException as exc:
        failed = True
        log_failure(exc)
        phase = '初始化连接' if gateway is None else '账户观察'
        fault = faults.classify(exc)
        if gateway is None and type(exc).__name__ == 'TqTimeoutError':
            fault.update(
                message='SDK 等待初始行情或交易账户数据超时',
                next_step='检查网络、期货公司接入和交易权限。超时不能判定密码错误。',
            )
        try:
            store.put(
                key,
                {
                    'state': 'failed',
                    'error': phase + ' · ' + fault['message'] + '。' + fault['next_step'],
                    'fault': dict(fault, phase=phase),
                    'updated_at': time.time(),
                },
            )
        except Exception as write_exc:
            log_failure(write_exc)
    finally:
        progress.touch('cleanup', 10)
        cleanup_fault = None
        try:
            writer.close()
        except Exception as exc:
            cleanup_fault = exc
            log_failure(exc)
        snapshot = {}
        if gateway is not None:
            try:
                snapshot = gateway.snapshot()
            except Exception as exc:
                cleanup_fault = cleanup_fault or exc
                log_failure(exc)
            try:
                gateway.close()
            except Exception as exc:
                cleanup_fault = cleanup_fault or exc
                log_failure(exc)
        try:
            if snapshot:
                store.put(key + '_last_account', snapshot)
            if not failed:
                if cleanup_fault:
                    store.put(
                        key,
                        {
                            'state': 'failed',
                            'error': '账户观察清理未确认，请检查日志及实际账户后重连',
                            'fault': faults.classify(cleanup_fault),
                            'updated_at': time.time(),
                        },
                    )
                else:
                    store.put(key, {'state': 'disconnected', 'updated_at': time.time(), **snapshot})
        except Exception as exc:
            log_failure(exc)
        progress.close()
        obs.emit('INFO', 'BROKER_EXITED', '账户观察进程已退出，不自动恢复交易', kind=kind)
        obs.flush(0.3)


if __name__ == '__main__':
    obs.install_hooks()
    os.environ['QUANT_DB_TIMEOUT'] = '0.2'
    store.init()
    if sys.argv[1] == 'broker':
        broker(sys.argv[2] if len(sys.argv) > 2 else 'simulation')
    elif sys.argv[1] == 'native':
        from .adapters.native_strategy import run

        run(sys.argv[2])
    else:
        raise SystemExit('未知后台运行模式')
