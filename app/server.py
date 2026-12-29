# Web 接口总入口：认证、策略、任务、账户及记录整理；交易指令由独立进程执行。
import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import secrets as random
import socket
import sqlite3
import threading
import time
import uuid
import zipfile
from contextlib import asynccontextmanager, closing
from functools import wraps
from importlib.metadata import version
from typing import Literal
from urllib.parse import urlparse

import psutil
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from . import (
    VERSION,
    alerts,
    capabilities,
    code_library,
    ledger,
    mcp_access,
    readiness,
    records,
    recovery,
    registry,
    risk,
    runtime_health,
    storage_health,
    store,
)
from . import observability as obs
from .adapters.tianqin import audit_identity
from .adapters.tqsdk.compatibility import SDK_VERSION
from .manager import Manager
from .paths import DATA, LOCAL, ROOT
from .secrets import FILE as CREDENTIAL_FILE
from .secrets import LIVE_FILE, save_live
from .secrets import save as save_credentials
from .studies import datasets, experiments, reports, shadow
from .subscriptions import MAX_PERIOD, validate_period

PREVIEW_KEY = random.token_bytes(32)
shutdown_callback = None
trading_lock = threading.RLock()


# 串行化会改变账户或任务状态的接口，避免配置更新与任务创建相互穿插。
def serialized(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with trading_lock:
            return fn(*args, **kwargs)

    return wrapped


# 枚举本机可用地址，优先展示真实网卡而非虚拟网卡。
def addresses():
    found = []
    for name, entries in psutil.net_if_addrs().items():
        for entry in entries:
            if entry.family == socket.AF_INET and not entry.address.startswith(('127.', '169.254.')):
                found.append(
                    {
                        'interface': name,
                        'ip': entry.address,
                        'primary': not any(
                            s in name.lower() for s in ('vmware', 'virtual', 'et_', '本地连接')
                        ),
                    }
                )
    return sorted(found, key=lambda x: not x['primary'])


# 使用随机盐和多轮 PBKDF2 派生密码摘要，不保存明文平台密码。
def hash_password(password, salt=None):
    salt = salt or random.token_hex(16)
    return salt + ':' + hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), 600000).hex()


# 用固定时长摘要比较校验平台密码。
def check_password(password, stored):
    return hmac.compare_digest(hash_password(password, stored.split(':')[0]), stored)


# 数据库只保存会话令牌的哈希，浏览器持有原令牌。
def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


# 服务启动时初始化数据库和管理器，退出时等待后台任务停止。
@asynccontextmanager
async def lifespan(app):
    store.init()
    if not store.meta('admin') and not (LOCAL / 'setup.token').exists():
        (LOCAL / 'setup.token').write_text(random.token_urlsafe(32), encoding='utf-8')
    app.state.mcp_digest = mcp_access.initialize(LOCAL)
    # 空闲连接只由服务生命周期持有，不向请求、后台线程或策略进程传递。
    with store.task_database_session():
        app.state.storage_start = storage_health.sample()
        app.state.manager = Manager()
        app.state.notifier = alerts.Notifier()
        obs.emit('INFO', 'PLATFORM_STARTED', '平台服务启动，不自动恢复旧交易任务')
        try:
            yield
        finally:
            app.state.notifier.close()
            await asyncio.to_thread(app.state.manager.shutdown)
            obs.emit('INFO', 'PLATFORM_STOPPED', '平台服务已停止')
            obs.flush()


app = FastAPI(title='青序 · 个人量化', docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
failures = {}


# 校验访问网络、主机、请求来源和会话，写接口必须带请求标识。
@app.middleware('http')
async def guard(request, call_next):
    remote = request.client.host if request.client else ''
    try:
        ip = ipaddress.ip_address(remote)
    except ValueError:
        return JSONResponse({'detail': '访问地址无效'}, status_code=403)
    if not (
        ip.is_loopback
        or ip in ipaddress.ip_network('10.0.0.0/8')
        or ip in ipaddress.ip_network('172.16.0.0/12')
        or ip in ipaddress.ip_network('192.168.0.0/16')
    ):
        return JSONResponse({'detail': '仅允许本机和家庭局域网访问'}, status_code=403)
    if not ip.is_loopback and request.scope["path"] != '/api/health':
        return JSONResponse({'detail': '管理与交易仅允许本机访问，远程仅提供健康探测'}, status_code=403)
    allowed = {'localhost', '127.0.0.1', *[a['ip'] for a in addresses()]}
    if request.url.hostname not in allowed:
        return JSONResponse({'detail': '主机地址不受支持，请使用本机或局域网IP'}, status_code=403)
    if request.method not in ('GET', 'HEAD', 'OPTIONS'):
        origin = request.headers.get('origin')
        if origin and urlparse(origin).netloc != request.headers.get('host'):
            return JSONResponse({'detail': '请求来源无效'}, status_code=403)
        if request.headers.get('x-quant-request') != '1':
            return JSONResponse({'detail': '请求标识缺失'}, status_code=403)
    path = request.scope["path"]
    public = path in ('/api/health', '/api/auth/status', '/api/auth/login', '/api/auth/setup')
    internal = path == '/api/internal/shutdown'
    # MCP 入口在请求体解析后独立校验本机身份，不能使用网页会话替代。
    if path.startswith('/api/') and not public and not internal and path != '/api/mcp/call':
        token = request.cookies.get('quant_session', '')

        def check_session():
            with store.connection() as db:
                return db.execute(
                    'SELECT 1 FROM sessions WHERE token=? AND expires>?', (token_hash(token), time.time())
                ).fetchone()

        # 即使数据库等待超时，也不能在 Web 事件循环中同步卡住所有请求。
        try:
            valid = await asyncio.to_thread(check_session)
        except sqlite3.Error:
            return JSONResponse({'detail': '平台数据库暂不可用，请检查系统日志'}, status_code=503)
        if not valid:
            return JSONResponse({'detail': '请登录平台'}, status_code=401)
    try:
        result = await call_next(request)
    except Exception as exc:
        event = obs.exception('API_FAILED', 'Web 接口出现异常，请在系统诊断按事件编号查询', exc)
        return JSONResponse({'detail': '操作失败，日志事件编号：' + event}, status_code=500)
    result.headers['X-Content-Type-Options'] = 'nosniff'
    result.headers['X-Frame-Options'] = 'DENY'
    result.headers['Referrer-Policy'] = 'same-origin'
    if path.startswith('/api/'):
        result.headers['Cache-Control'] = 'no-store'
    return result


class Body(BaseModel):
    model_config = ConfigDict(extra='forbid')


class McpCall(Body):
    name: str = Field(max_length=64)
    arguments: dict = Field(default_factory=dict)


@app.post('/api/mcp/call')
def mcp_call(request: Request, body: McpCall):
    from .mcp_tools import invoke

    digest = hashlib.sha256(request.headers.get('x-qingxu-mcp', '').encode()).digest()
    if not hmac.compare_digest(request.app.state.mcp_digest, digest):
        raise HTTPException(401, 'MCP 本机身份不匹配')
    return invoke(body.name, body.arguments)


class Auth(Body):
    password: SecretStr
    token: str = ''


class Strategy(Body):
    name: str = Field(min_length=1, max_length=60)
    plugin: str
    params: dict = Field(default_factory=dict)
    enabled: bool = True


class Run(Body):
    strategy_id: str
    kind: str
    symbol: str = Field(
        pattern=r'^(SHFE|DCE|CZCE|INE|GFEX|CFFEX)\.[A-Za-z]{1,4}[0-9]{3,4}$|^KQ\.m@(SHFE|DCE|CZCE|INE|GFEX)\.[A-Za-z]{1,4}$'
    )
    bar_seconds: int = Field(default=60, strict=True, ge=1, le=MAX_PERIOD)
    auto_resume: Literal["off", "crash", "restart", "both"] = "off"
    split_mode: Literal["official", "contract"] = "official"
    binding_confirmation: str = ""
    _valid_period = field_validator("bar_seconds")(validate_period)
    start: str = '2026-11-23'
    end: str = '2026-12-04'
    balance: float = Field(default=100000, gt=0, le=100000000)
    commission: float = Field(default=5, ge=0, le=10000)
    live_confirmation: str = ''
    account_key: str = ''
    preview_token: str = ''


class Stop(Body):
    flatten: bool = False


class RecordMove(Body):
    action: str


class RecordReview(Body):
    confirmed: bool = False
    note: str = Field(default='', max_length=500)


class RecordPurge(Body):
    confirmation: str = ''


class RiskSettings(Body):
    enabled: bool = False
    pause_opening: bool = False
    max_contract_lots: int = Field(default=1, ge=1, le=10000)
    max_total_lots: int = Field(default=3, ge=1, le=10000)
    max_margin_ratio: float = Field(default=0.4, gt=0, le=1)
    margin_estimate_rate: float = Field(default=0.2, gt=0, le=1)
    max_natural_day_loss: float = Field(default=0, ge=0)
    max_orders_per_minute: int = Field(default=20, ge=1, le=10000)
    max_insert_per_second: int = Field(default=5, ge=1, le=10000)
    max_cancel_per_second: int = Field(default=5, ge=1, le=10000)
    max_operations_per_minute: int = Field(default=180, ge=2, le=10000)
    max_trading_loss: int = Field(default=0, ge=0, le=10000000000)
    max_drawdown: int = Field(default=0, ge=0, le=10000000000)
    max_strategy_lots: int = Field(default=0, ge=0, le=10000000000)
    max_strategy_loss: int = Field(default=0, ge=0, le=10000000000)
    max_day_orders: int = Field(default=0, ge=0, le=10000000000)
    max_day_cancels: int = Field(default=0, ge=0, le=10000000000)
    max_day_volume: int = Field(default=0, ge=0, le=10000000000)
    max_active: int = Field(default=0, ge=0, le=10000000000)
    max_rejections: int = Field(default=0, ge=0, le=10000000000)
    max_deviation_ticks: int = Field(default=0, ge=0, le=10000000000)
    delivery_months: int = Field(default=0, ge=0, le=120)
    expiry_days: int = Field(default=0, ge=0, le=10000000000)
    deadlines: dict[str, str] = Field(default_factory=dict)
    reduce_reserve: int = Field(default=30, ge=1, le=9999)


class AlertSettings(Body):
    enabled: bool = False
    url: SecretStr


class Credentials(Body):
    username: str = Field(min_length=1, max_length=128)
    password: SecretStr


class LiveCredentials(Body):
    connect: bool = True
    broker_id: str = Field(min_length=2, max_length=80)
    account_id: str = Field(min_length=1, max_length=128)
    password: SecretStr


class Password(Body):
    current: SecretStr
    password: SecretStr


class SourceCheck(Body):
    source: str = Field(max_length=128000)


class SourceSave(SourceCheck):
    base_revision: str | None = None
    message: str = Field(default='', max_length=200)


class SourceDelete(Body):
    base_revision: str


# 提供启动脚本使用的只读存活检查，不暴露账户资料。
def manager_healthy():
    manager = getattr(app.state, 'manager', None)
    if not manager or not hasattr(manager, 'watchdog'):
        return True
    state = runtime_health.read('supervisor')
    return (
        manager.watchdog.is_alive()
        and manager.thread.is_alive()
        and state.get('instance') == manager.supervisor_instance
        and time.time() - state.get('updated_at', 0) <= 10
    )


@app.get('/api/health')
def health():
    healthy = manager_healthy()
    manager = getattr(app.state, 'manager', None)
    issues = 0
    if manager and hasattr(manager, 'lock'):
        with manager.lock:
            targets = [
                ('broker', getattr(manager, 'broker', None)),
                ('live_broker', getattr(manager, 'live_broker', None)),
            ]
            targets.extend(
                ('native-' + tid, process) for tid, process in getattr(manager, 'children', {}).items()
            )
        for key, process in targets:
            if process is None:
                continue
            progress = runtime_health.read(key)
            if (
                process.poll() is not None
                or runtime_health.halt_path(key).exists()
                or progress
                and (
                    time.time() - progress.get('updated_at', 0) > 10
                    or progress.get('blocked_seconds', 0) > progress.get('budget_seconds', 90)
                )
            ):
                issues += 1
    return JSONResponse(
        {
            'ok': healthy,
            'app': 'qingxu',
            'version': VERSION,
            'supervision': 'healthy' if healthy else 'degraded',
            'runtime': 'degraded' if issues else 'healthy',
        },
        status_code=200 if healthy else 503,
    )


@app.get('/api/capabilities')
def current_capabilities(kind: str = 'simulation'):
    if kind not in ('simulation', 'live'):
        raise HTTPException(400, '账户类型无效')
    broker = store.meta('live_broker' if kind == 'live' else 'broker', {})
    result = broker.get('capabilities') or capabilities.describe()
    stale = broker.get('state') != 'connected' or time.time() - broker.get('updated_at', 0) > 10
    return {**result, 'stale': stale, 'kind': kind, 'connection_state': broker.get('state', 'disconnected')}


# 返回是否已设置密码及当前浏览器是否已登录。
@app.get('/api/auth/status')
def auth_status(request: Request):
    token = request.cookies.get('quant_session', '')
    with store.connection() as db:
        valid = db.execute(
            'SELECT 1 FROM sessions WHERE token=? AND expires>?', (token_hash(token), time.time())
        ).fetchone()
    return {'configured': bool(store.meta('admin')), 'authenticated': bool(valid)}


# 创建有时限的登录会话，并设置 HttpOnly 同源 Cookie。
def session(response):
    token = random.token_urlsafe(40)
    with store.connection() as db:
        db.execute('DELETE FROM sessions WHERE expires<?', (time.time(),))
        db.execute('INSERT INTO sessions VALUES(?,?)', (token_hash(token), time.time() + 28800))
    response.set_cookie('quant_session', token, httponly=True, samesite='strict', max_age=28800)


# 首次密码设置必须来自本机，且持有一次性启动令牌。
@app.post('/api/auth/setup')
def setup(body: Auth, request: Request, response: Response):
    if not ipaddress.ip_address(request.client.host).is_loopback:
        raise HTTPException(403, '首次设置必须在本机完成')
    setup_file = LOCAL / 'setup.token'
    if (
        store.meta('admin')
        or not setup_file.exists()
        or not hmac.compare_digest(setup_file.read_text(encoding='utf-8'), body.token)
    ):
        raise HTTPException(403, '首次设置链接已失效，请使用启动脚本打开平台')
    password = body.password.get_secret_value()
    # 个人平台按用户要求不限制位数；仅拒绝空密码，不截断或修改输入。
    if not password:
        raise HTTPException(400, '平台密码不能为空')
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT 1 FROM meta WHERE key='admin'").fetchone():
            raise HTTPException(409, '平台已完成设置')
        db.execute('INSERT INTO meta VALUES(?,?)', ('admin', store.dump(hash_password(password))))
    setup_file.unlink(missing_ok=True)
    session(response)
    return {'ok': True}


# 校验平台密码并限制连续失败尝试，成功后签发会话。
@app.post('/api/auth/login')
def login(body: Auth, request: Request, response: Response):
    host = request.client.host
    attempts = [t for t in failures.get(host, []) if t > time.time() - 60]
    failures[host] = attempts
    if len(attempts) >= 8:
        raise HTTPException(429, '尝试次数过多，请一分钟后再试')
    stored = store.meta('admin')
    if not stored or not check_password(body.password.get_secret_value(), stored):
        attempts.append(time.time())
        raise HTTPException(401, '平台密码不正确')
    failures.pop(host, None)
    session(response)
    return {'ok': True}


# 只撤销当前浏览器会话，不停止后台交易任务。
@app.post('/api/auth/logout')
def logout(request: Request, response: Response):
    with store.connection() as db:
        db.execute(
            'DELETE FROM sessions WHERE token=?', (token_hash(request.cookies.get('quant_session', '')),)
        )
    response.delete_cookie('quant_session')
    return {'ok': True}


# 校验旧密码后更新摘要，撤销原有登录会话。
@app.post('/api/auth/password')
def change_password(body: Password, response: Response):
    if not check_password(body.current.get_secret_value(), store.meta('admin')):
        raise HTTPException(400, '原密码不正确')
    if not body.password.get_secret_value():
        raise HTTPException(400, '新密码不能为空')
    store.put('admin', hash_password(body.password.get_secret_value()))
    with store.connection() as db:
        db.execute('DELETE FROM sessions')
    session(response)
    return {'ok': True}


# 向网页返回本机 SDK 提示目录，不调用行情或交易接口。
@app.get('/api/sdk/reference')
def sdk_reference():
    from .adapters.sdk_reference import reference

    return reference()


# 枚举策略源码及静态元数据，读取过程不执行用户代码。
@app.get('/api/code')
def code_files():
    items = []
    for path in sorted(registry.PLUGINS.glob('*.py')):
        if path.name.startswith('_'):
            continue
        try:
            data = code_library.read(path.stem)
            items.append({k: data[k] for k in ('plugin', 'revision', 'spec', 'error')})
        except (ValueError, OSError):
            continue
    return items


# 检查语法、入口和默认参数，返回可定位的诊断信息。
@app.post('/api/code/check')
def check_source(body: SourceCheck):
    try:
        from .strategy_review import inspect_calls

        spec = registry.inspect_source(body.source)
        registry.validate_spec(spec, {})
        return {
            'ok': True,
            'spec': spec,
            'import_offset': registry.import_offset(body.source),
            'sdk_calls': inspect_calls(body.source),
            'diagnostics': registry.contract_review(registry.parse(body.source))[1],
            'message': '普通Python语法及可识别参数检查通过；未执行代码、未验证账户权限或交易行为',
        }
    except ValueError as exc:
        return {
            'ok': False,
            'spec': None,
            'diagnostics': [
                {'message': str(exc), 'line': getattr(exc, 'line', 1), 'column': getattr(exc, 'column', 1)}
            ],
        }


# 读取指定模板源码及版本信息，文件名必须通过路径校验。
@app.get('/api/code/{plugin}')
def get_code(plugin: str):
    try:
        return code_library.read(plugin)
    except FileNotFoundError:
        raise HTTPException(404, '源码模板不存在')
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get('/api/code/{plugin}/download')
def download_source(plugin: str):
    from fastapi.responses import PlainTextResponse

    try:
        data = code_library.read(plugin)
    except (ValueError, FileNotFoundError):
        raise HTTPException(404, '策略文件不存在')
    return PlainTextResponse(
        data['source'], headers={'Content-Disposition': f'attachment; filename="{plugin}.py"'}
    )


# 通过源码哈希检查并发修改，再保存新版本。
@app.put('/api/code/{plugin}')
def save_code(plugin: str, body: SourceSave):
    try:
        return code_library.save(plugin, body.source, body.base_revision, body.message)
    except code_library.Conflict as exc:
        raise HTTPException(409, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


# 删除前检查策略引用和运行任务，历史源码继续保留。
@app.delete('/api/code/{plugin}')
def delete_code(plugin: str, body: SourceDelete):
    try:
        code_library.remove(plugin, body.base_revision)
        return {'ok': True}
    except FileNotFoundError:
        raise HTTPException(404, '源码模板不存在')
    except code_library.Conflict as exc:
        raise HTTPException(409, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


# 读取已保存的历史版本，恢复时仍需用户再次保存。
@app.get('/api/code/{plugin}/versions/{vid}')
def code_history(plugin: str, vid: str):
    try:
        return code_library.history_source(plugin, vid)
    except FileNotFoundError:
        raise HTTPException(404, '源码版本不存在')
    except ValueError as exc:
        raise HTTPException(400, str(exc))


# 列出可用策略模板及其参数定义。
@app.get('/api/templates')
def templates():
    return registry.templates()


# 列出用户当前可见的策略实例，不包含已软删除实例。
@app.get('/api/strategies')
def strategies():
    return store.rows('SELECT * FROM strategies WHERE deleted=0 ORDER BY created DESC')


# 统一校验策略名称及模板参数，供创建和编辑共用。
def strategy_values(body):
    if not body.name.strip():
        raise HTTPException(400, '策略名称不能为空')
    try:
        return registry.validate(body.plugin, body.params)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


# 创建独立参数实例，不启动回测或交易。
@app.post('/api/strategies')
def add_strategy(body: Strategy):
    params = strategy_values(body)
    sid = uuid.uuid4().hex[:16]
    with store.connection() as db:
        db.execute(
            'INSERT INTO strategies(id,name,plugin,params,enabled,created) VALUES(?,?,?,?,?,?)',
            (sid, body.name.strip(), body.plugin, store.dump(params), int(body.enabled), time.time()),
        )
    return {'id': sid}


# 更新实例参数，已运行任务继续使用自己的快照。
@app.put('/api/strategies/{sid}')
def edit_strategy(sid: str, body: Strategy):
    params = strategy_values(body)
    with store.connection() as db:
        changed = db.execute(
            'UPDATE strategies SET name=?,plugin=?,params=?,enabled=? WHERE id=? AND deleted=0',
            (body.name.strip(), body.plugin, store.dump(params), int(body.enabled), sid),
        ).rowcount
    if not changed:
        raise HTTPException(404, '策略不存在')
    return {'ok': True, 'message': '参数已保存；已有任务保持原参数快照'}


# 软删除策略实例；运行任务和历史结果不会随之被删除。
@app.delete('/api/strategies/{sid}')
def delete_strategy(sid: str):
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute(
            "SELECT 1 FROM tasks WHERE json_extract(config,'$.strategy_id')=? AND status IN ('queued','starting','running','stopping')",
            (sid,),
        ).fetchone():
            raise HTTPException(409, '请先停止该策略的运行任务')
        changed = db.execute('UPDATE strategies SET deleted=1 WHERE id=? AND deleted=0', (sid,)).rowcount
    if not changed:
        raise HTTPException(404, '策略不存在')
    return {'ok': True, 'message': '策略已删除；历史结果保留'}


# 去除列表中的大块源码和明细，详情仍可访问完整运行结果。
def public_task(task, detail=False):
    cfg = dict(task['config'])
    cfg['snapshot'] = {'spec': cfg['snapshot']['spec']}
    task = {**task, 'config': cfg}
    if detail:
        task['changed_dependencies'] = registry.research.changed(
            registry.PLUGINS, cfg.get('binding', {}).get('dependencies', {})
        )
    if not detail:
        result = task['result']
        task['result'] = {
            k: result.get(k)
            for k in (
                'symbol',
                'account_type',
                'account',
                'position',
                'quote',
                'target',
                'quote_updates',
                'signal_count',
                'trade_count',
                'statistics',
                'updated_at',
                'waiting_market',
            )
        }
    return task


# 按记录位置、任务类型和页码读取历史任务。
@app.get('/api/tasks')
def tasks(location: str = 'active', kind: str = 'all', offset: int = 0):
    # 先按记录位置和任务类型筛选，再分页，归档不会挤占当前任务的展示名额。
    if (
        location not in ('active', 'archived', 'trash')
        or kind not in ('all', 'backtest', 'simulation', 'live')
        or offset < 0
    ):
        raise HTTPException(400, '记录筛选条件无效')
    where = " WHERE COALESCE(r.location,'active')=?"
    args = [location]
    if kind != 'all':
        where += ' AND t.kind=?'
        args.append(kind)
    return [
        public_task(t)
        for t in store.rows(
            store.TASK_SELECT + where + ' ORDER BY t.created DESC LIMIT 200 OFFSET ?', (*args, offset)
        )
    ]


# 校验账户、合约、参数和重复任务，再写入等待队列；实盘须单独确认。
@app.post('/api/tasks')
@serialized
def create_task(body: Run):
    return prepare_task(body, False)


@app.post('/api/live/preview')
@serialized
def live_preview(body: Run):
    if body.kind != 'live':
        raise HTTPException(400, '仅预览实盘')
    return prepare_task(body, True)


@app.post('/api/tasks/preview')
@serialized
def research_preview(body: Run):
    if body.kind not in ('simulation', 'backtest'):
        raise HTTPException(400, '请使用实盘预览')
    return prepare_task(body, True)


def prepare_task(body, preview, experiment=None):
    if not manager_healthy():
        raise HTTPException(409, '独立监督异常或进度过期，禁止创建新任务；请先检查系统诊断')
    if body.kind not in ('backtest', 'simulation', 'live'):
        raise HTTPException(400, '仅支持历史回测、快期模拟或实盘')
    if body.symbol.startswith('KQ.'):
        raise HTTPException(400, '原生策略运行请选择明确的实际交易合约；主连可在脚本中用于行情研究')
    if body.kind == 'live':
        if runtime_health.halt_path('live_broker').exists():
            raise HTTPException(409, '实盘账户已熔断，请核对持仓和挂单')
        if not store.meta('risk_live', {}).get('enabled'):
            raise HTTPException(409, '请先到系统诊断配置并启用实盘开仓风控')
        profile = store.meta('live_profile', {})
        if not LIVE_FILE.exists() or not profile.get('key'):
            raise HTTPException(409, '请先在本机配置实盘账户')
        if (not preview and body.live_confirmation != '实盘交易') or body.account_key != profile['key']:
            raise HTTPException(400, '请核对当前实盘账户，并明确确认实盘交易')
    if version('tqsdk') != SDK_VERSION:
        raise HTTPException(409, f'当前SDK版本尚未完成兼容验证，请使用已验证版本{SDK_VERSION}')
    if not CREDENTIAL_FILE.exists():
        raise HTTPException(400, '请先配置快期账户')
    strategies = store.rows('SELECT * FROM strategies WHERE id=? AND deleted=0', (body.strategy_id,))
    if not strategies or not strategies[0]['enabled']:
        raise HTTPException(400, '策略不存在或已停用')
    strat = strategies[0]
    try:
        snap = registry.snapshot(strat['plugin'])
        params = registry.validate_spec(
            snap['spec'], {**strat['params'], **(experiment or {}).get('values', {})}
        )
        binding = registry.binding_report(snap['source'], params, body.symbol, body.split_mode)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if body.auto_resume != 'off' and (body.kind == 'backtest' or not binding.get('template')):
        raise HTTPException(400, '自动恢复仅支持已核对内置交易策略')
    if preview and body.kind != 'live' and experiment is None:
        return {'binding': binding}
    if (
        not preview
        and (binding['requires_review'] or body.binding_confirmation)
        and body.binding_confirmation != binding['digest']
    ):
        raise HTTPException(409, '行情合约不同、动态订阅或预览已变化，请重新核对绑定结果')
    if snap['spec'].get('bar_seconds', body.bar_seconds) != body.bar_seconds:
        raise HTTPException(400, f"该策略K线周期固定为{snap['spec']['bar_seconds']}秒，请按策略要求选择")
    from datetime import date

    if body.kind == 'backtest':
        try:
            start, end = date.fromisoformat(body.start), date.fromisoformat(body.end)
            if start >= end or (end - start).days > 366 or end >= date.today():
                raise ValueError()
        except ValueError:
            raise HTTPException(400, '回测日期无效：结束日在今天之前，范围不超过一年')
    else:
        broker = store.meta('live_broker' if body.kind == 'live' else 'broker', {})
        if broker.get('state') != 'connected' or time.time() - broker.get('updated_at', 0) > 10:
            raise HTTPException(409, '交易账户尚未连接，请先连接账户')
        if body.kind == 'live' and (
            broker.get('account_key') != body.account_key
            or not profile.get('identity')
            or broker.get('identity') != profile['identity']
        ):
            raise HTTPException(409, '实盘连接账户与当前配置不一致，请重新连接')
    if body.kind == 'live':
        rules = risk.validate(store.meta('risk_live', {}))
        summary = dict(
            auto_resume=body.auto_resume,
            binding=binding,
            account=profile['key'],
            strategy=body.strategy_id,
            symbol=body.symbol,
            bar=body.bar_seconds,
            source=hashlib.sha256(snap['source'].encode()).hexdigest(),
            params=params,
            risk=rules,
        )
        stamp = str(time.time_ns()) if preview else body.preview_token.partition('.')[0]
        digest = hmac.new(
            PREVIEW_KEY, (stamp + json.dumps(summary, sort_keys=True)).encode(), 'sha256'
        ).hexdigest()
        token = stamp + '.' + digest
        if preview:
            return {**summary, 'preview_token': token}
        if not (
            stamp.isascii()
            and stamp.isdigit()
            and len(stamp) <= 20
            and 0 <= time.time_ns() - int(stamp) <= 120_000_000_000
            and hmac.compare_digest(token.encode(), body.preview_token.encode())
        ):
            raise HTTPException(409, '实盘预览已失效或代码、参数、风控已变化，请重新核对')
    tid = uuid.uuid4().hex[:16]
    config = {
        **body.model_dump(),
        'name': strat['name'],
        'plugin': strat['plugin'],
        'params': params,
        'snapshot': snap,
        'sdk_version': version('tqsdk'),
        'app_version': VERSION,
    }
    config.pop('preview_token', None)
    config['binding'] = binding
    if body.kind != 'backtest':
        config['identity'] = broker.get('identity')
        config['recovery_risk'] = risk.validate(store.meta('risk_' + body.kind, {}))
    if body.kind == 'live':
        config['confirmed'] = summary
    if experiment is not None:
        config.update(experiment=experiment, binding_confirmation=binding['digest'])
        return config
    config['config_sha256'] = hashlib.sha256(
        json.dumps(config, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    ).hexdigest()
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if body.kind == 'live':
            db.execute(
                "DELETE FROM meta WHERE key LIKE 'used-preview:%' AND CAST(value AS REAL)<?",
                (time.time() - 180,),
            )
            if not db.execute(
                'INSERT OR IGNORE INTO meta VALUES(?,?)', ('used-preview:' + digest, store.dump(time.time()))
            ).rowcount:
                raise HTTPException(409, '该实盘确认已经使用，请重新核对')
        if (
            body.kind != 'backtest'
            and db.execute(
                "SELECT 1 FROM tasks WHERE kind=? AND json_extract(config,'$.symbol')=? AND status IN ('queued','starting','running','stopping')",
                (body.kind, body.symbol),
            ).fetchone()
        ):
            raise HTTPException(409, '该合约已有平台策略运行')
        if (
            db.execute(
                "SELECT COUNT(*) FROM tasks WHERE status IN ('queued','starting','running','stopping')"
            ).fetchone()[0]
            >= 12
        ):
            raise HTTPException(409, '运行任务过多，请先结束部分任务')
        db.execute(
            'INSERT INTO tasks(id,kind,status,config,created,updated) VALUES(?,?,?,?,?,?)',
            (tid, body.kind, 'queued', store.dump(config), time.time(), time.time()),
        )
    store.event(tid, '任务已创建，代码、参数及SDK版本快照已保存')
    return {'id': tid}


@app.post('/api/studies/plan')
@serialized
def plan_backtests(plan: experiments.Plan):
    def freeze(slot):
        run = Run(
            strategy_id=plan.strategy_id,
            kind="backtest",
            symbol=plan.symbol,
            balance=plan.balance,
            commission=plan.commission,
            start=slot["start"],
            end=slot["end"],
            bar_seconds=plan.bar_seconds,
        )
        return prepare_task(run, True, slot)

    try:
        return experiments.submit(plan, freeze)
    except ValueError:
        raise HTTPException(400, "参数网格、任务数量或冻结条件无效，请检查后重新预览") from None


@app.post('/api/studies/datasets')
def dataset_review(body: datasets.Review):
    try:
        return datasets.review(body)
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, '数据集格式或摘要无效') from None


@app.post('/api/studies/shadow')
def risk_observation(budget: shadow.Budget):
    try:
        return shadow.monitor(budget)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


@app.post('/api/studies/report')
def study_report(request: reports.Study):
    try:
        return reports.report(request)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


# 返回单次运行详情和最近事件，包含归档及核对状态。
@app.get('/api/tasks/{tid}')
def get_task(tid: str):
    task = store.task(tid)
    if not task:
        raise HTTPException(404, '任务不存在')
    return {
        **public_task(task, True),
        'events': store.rows('SELECT * FROM events WHERE task_id=? ORDER BY id DESC LIMIT 80', (tid,)),
    }


# 导出运行快照和结果，便于离线复核。
@app.get('/api/tasks/{tid}/export')
def export_task(tid: str):
    task = store.task(tid)
    if not task:
        raise HTTPException(404, '任务不存在')
    return JSONResponse(
        task, headers={'Content-Disposition': f'attachment; filename="run-{task["id"]}.json"'}
    )


@app.get('/api/tasks/{tid}/source')
def export_task_source(tid: str):
    from fastapi.responses import PlainTextResponse

    task = store.task(tid)
    if not task:
        raise HTTPException(404, '任务不存在')
    snapshot = task['config']['snapshot']
    source = snapshot['source']
    if snapshot['spec'].get('engine') == 'tqsdk':
        config = task['config']
        source = registry.bind_source(
            source,
            config['params'],
            config['symbol'],
            legacy_spec=None if 'contracts' in config.get('binding', {}) else snapshot['spec'],
        )
    return PlainTextResponse(
        source, headers={'Content-Disposition': f'attachment; filename="strategy-{task["id"]}.py"'}
    )


@app.get('/api/tasks/{tid}/check')
def check_task_account(tid: str):
    task = store.task(tid)
    if not task:
        raise HTTPException(404, '任务不存在')
    return records.account_check(task)


def record_operation(fn, *args):
    # 整理失败返回可理解的提示；文件访问错误不能泄露系统路径或凭据。
    try:
        fn(*args)
    except records.RecordError as exc:
        raise HTTPException(409, str(exc))
    except OSError:
        raise HTTPException(409, '结果文件正在被占用，请稍后重试；平台记录尚未清除')
    return {'ok': True}


@app.post('/api/tasks/{tid}/record')
@serialized
def move_task_record(tid: str, body: RecordMove):
    return record_operation(records.move, tid, body.action)


@app.post('/api/tasks/{tid}/review')
@serialized
def review_task_record(tid: str, body: RecordReview):
    return record_operation(records.review, tid, body.confirmed, body.note)


@app.delete('/api/tasks/{tid}')
@serialized
def purge_task_record(tid: str, body: RecordPurge):
    return record_operation(records.purge, tid, body.confirmation)


# 已结束任务只允许预览和明确确认独立平仓，提交不代表成交。
@app.post('/api/tasks/{tid}/exit')
@serialized
def exit_task(tid: str, body: recovery.Confirm):
    recovery.require(manager_healthy(), '监督进程未就绪')
    return recovery.prepare(tid, body, PREVIEW_KEY)


@app.post('/api/tasks/{tid}/resume')
@serialized
def resume_task(tid: str, body: recovery.Confirm):
    recovery.require(
        manager_healthy() and tid not in getattr(app.state.manager, 'children', {}),
        '监督进程未就绪或原进程仍存在',
    )
    return recovery.prepare(tid, body, PREVIEW_KEY, resuming=True)


@app.post('/api/tasks/{tid}/stop')
def stop_task(tid: str, body: Stop):
    task = store.task(tid)
    if not task or task['status'] not in store.ACTIVE:
        raise HTTPException(409, '任务已经结束')
    if body.flatten and task['kind'] == 'backtest':
        raise HTTPException(400, '历史回测请使用取消任务')
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('SELECT kind,status,command FROM tasks WHERE id=?', (tid,)).fetchone()
        if not current or current['status'] not in store.ACTIVE:
            raise HTTPException(409, '任务已经结束')
        command = 'flatten' if body.flatten else 'stop'
        if current['command']:
            if current['command'] != command:
                raise HTTPException(409, '已有不同停止指令正在执行，请核对结果')
            return {'ok': True, 'command_id': tid + '-' + command}
        status = (
            ('cancelled' if current['kind'] == 'backtest' else 'stopped')
            if current['status'] == 'queued'
            else 'stopping'
        )
        db.execute(
            'UPDATE tasks SET command=?,status=?,updated=? WHERE id=?',
            ('flatten' if body.flatten else 'stop', status, time.time(), tid),
        )
    store.event(tid, '请求平仓并停止' if body.flatten else '请求停止；交易账户持仓将保留')
    return {'ok': True, 'command_id': tid + '-' + command}


# 读取实时账户快照，并用心跳判断是否已过期。
@app.get('/api/account')
def account():
    b = store.meta('broker', {'state': 'disconnected'})
    return {
        **b,
        'stale': time.time() - b.get('updated_at', 0) > 10,
        'active_task_count': store.active_count('simulation'),
    }


@app.get('/api/diagnostics')
def diagnostics():
    manager = app.state.manager
    states = {}
    for key, proc in (
        ('broker', getattr(manager, 'broker', None)),
        ('live_broker', getattr(manager, 'live_broker', None)),
    ):
        progress = runtime_health.read(key)
        label = 'broker-live' if key == 'live_broker' else 'broker'
        if progress.get('instance') != getattr(manager, 'worker_ids', {}).get(label):
            progress = {}
        states[key] = {
            'process_alive': bool(proc is not None and proc.poll() is None),
            'progress': progress,
            'halted': runtime_health.halt_path(key).exists(),
        }
    # 原生脚本各有独立进程，必须与只读账户观察进程分别展示。
    with manager.lock:
        for tid, proc in getattr(manager, 'children', {}).items():
            key = 'native-' + tid
            progress = runtime_health.read(key)
            if progress.get('instance') != getattr(manager, 'worker_ids', {}).get(tid):
                progress = {}
            states[key] = {
                'task_id': tid,
                'kind': manager.child_kinds.get(tid),
                'process_alive': proc.poll() is None,
                'progress': progress,
                'halted': runtime_health.halt_path(key).exists(),
            }
    return {
        'workers': states,
        'storage': storage_health.sample(getattr(app.state, 'storage_start', None)),
        'manual_connect': os.environ.get('QUANT_MANUAL_CONNECT') == '1',
        'supervisor_alive': bool(getattr(manager, 'thread', None) and manager.thread.is_alive()),
        'watchdog_alive': bool(getattr(manager, 'watchdog', None) and manager.watchdog.is_alive()),
        'logs': obs.status(),
        'alerts': alerts.settings(),
        'notifier_alive': app.state.notifier.thread.is_alive(),
    }


@app.get('/api/logs')
def system_logs(level: str = '', query: str = '', limit: int = 200):
    if (
        level not in ('', 'INFO', 'WARNING', 'ERROR', 'CRITICAL')
        or not 1 <= limit <= 1000
        or len(query) > 200
    ):
        raise HTTPException(400, '日志筛选无效')
    return obs.read_logs(level, query, limit)


@app.get('/api/logs/export')
def export_logs():
    return JSONResponse(
        obs.read_logs(limit=1000),
        headers={'Content-Disposition': 'attachment; filename="qingxu-safe-logs.json"'},
    )


@app.get('/api/audit')
def audit_records(kind: str = '', task_id: str = '', order_id: str = ''):
    if kind not in ('', 'simulation', 'live') or len(task_id) > 64:
        raise HTTPException(400, '账本筛选无效')
    return ledger.read(kind, task_id, order_id=order_id)


@app.get('/api/audit/{seq}/order')
def audit_order(seq: int, task_view: bool = False, after: int = Query(default=0, ge=0, le=2**63 - 1)):
    if not 0 < seq < 2**63:
        raise HTTPException(400, "流水编号无效")
    try:
        return ledger.order_events(seq, after, task_view=task_view)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


class CheckAccount(Body):
    review_task: str = Field(default='', max_length=64)
    note: str = Field(default='', max_length=300)
    pre_balance: float | None = Field(default=None, allow_inf_nan=False)
    deposit: float | None = Field(default=None, allow_inf_nan=False)
    withdraw: float | None = Field(default=None, allow_inf_nan=False)
    margin: float | None = Field(default=None, allow_inf_nan=False)
    frozen_margin: float | None = Field(default=None, allow_inf_nan=False)
    available: float | None = Field(default=None, allow_inf_nan=False)

    identity: str
    day: str = ''
    symbol: str = Field(default='', pattern=r'^$|^(SHFE|DCE|CZCE|INE|GFEX|CFFEX)\.[A-Za-z]{1,4}[0-9]{3,4}$')
    target: str = Field(default='', pattern=r'^$|^(SHFE|DCE|CZCE|INE|GFEX|CFFEX)\.[A-Za-z]{1,4}[0-9]{3,4}$')
    balance: float | None = Field(default=None, allow_inf_nan=False)
    commission: float | None = Field(default=None, allow_inf_nan=False)
    gross: int | None = Field(default=None, ge=0)
    volume: int | None = Field(default=None, ge=0)


@app.get('/api/live/readiness')
def live_readiness():
    """报告只用已有数据，不启动账户观察或实盘策略。"""
    manager = app.state.manager
    return readiness.report(
        CREDENTIAL_FILE.exists(),
        LIVE_FILE.exists(),
        hasattr(manager, 'watchdog') and manager_healthy(),
        manager,
    )


@app.get('/api/candidate/simulation')
def simulation_evidence():
    from .acceptance import report
    from .reconciliation import current

    try:
        book, snap = current("simulation")
        return report(book, snap)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get('/api/reconciliation/{kind}')
def reconciliation_state(kind: str):
    from .reconciliation import history

    try:
        return history(kind)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post('/api/reconciliation/{kind}')
@serialized
def record_check(kind: str, body: CheckAccount):
    from .reconciliation import record

    try:
        return record(kind, body)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


class StatementFile(Body):
    identity: str
    day: str
    content: str = Field(max_length=1400000)


@app.post('/api/reconciliation/live/file')
def check_statement(body: StatementFile):
    import base64

    from .statement_check import compare_file

    try:
        return compare_file(body.identity, body.day, base64.b64decode(body.content, validate=True))
    except ValueError:
        raise HTTPException(409, '结算文件核对失败，请检查账户、交易日、已有观察和人民币结算单格式') from None


@app.get('/api/risk/{kind}')
def risk_settings(kind: str):
    if kind not in ('simulation', 'live'):
        raise HTTPException(400, '账户类型无效')
    return {**risk.DEFAULTS, **store.meta('risk_' + kind, {})}


@app.put('/api/risk/{kind}')
@serialized
def save_risk_settings(kind: str, body: RiskSettings):
    if kind not in ('simulation', 'live'):
        raise HTTPException(400, '账户类型无效')
    try:
        config = risk.validate(body.model_dump())
    except ValueError as exc:
        raise HTTPException(400, '请核对风控限额和截止日期') from exc
    ledger.Ledger(kind, store.meta('live_profile', {}).get('key', 'configuration')).append(
        'RISK_CONFIG_REQUEST', config
    )
    store.put('risk_' + kind, config)
    obs.emit('WARNING', 'RISK_CONFIG_CHANGED', '用户更新了账户开仓风控，约一秒内应用', kind=kind)
    return {'ok': True}


@app.post('/api/diagnostics/halt/{kind}')
@serialized
def emergency_halt(kind: str):
    if kind not in ('simulation', 'live'):
        raise HTTPException(400, '账户类型无效')
    runtime_health.latch('live_broker' if kind == 'live' else 'broker', 'user_requested')
    # 重连会清除账户熔断。人工接管时另行锁住原任务，防止旧断点重新发单。
    with app.state.manager.lock:
        waiting = set(getattr(app.state.manager, 'resumes', ()))
        with store.connection() as db:
            db.execute(
                "UPDATE tasks SET status='stopped',command='stop',updated=? WHERE kind=? AND status='queued'",
                (time.time(), kind),
            )
        for row in store.rows("SELECT id,status FROM tasks WHERE kind=?", (kind,)):
            if row['status'] in store.ACTIVE or row['id'] in waiting:
                runtime_health.latch('native-' + row['id'], 'user_requested')
    return {'ok': True, 'message': '已禁止新增交易；后台尝试撤销本策略挂单，持仓保留，请在交易客户端核对'}


@app.post('/api/diagnostics/disconnect/{kind}')
@serialized
def force_disconnect(kind: str, body: RecordPurge):
    if kind not in ('simulation', 'live') or body.confirmation != '强制断开':
        raise HTTPException(400, '需要明确输入“强制断开”确认')
    try:
        app.state.manager.force_disconnect(kind)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {'ok': True, 'message': '已断开平台进程，未确认委托是否撤销；请立即在交易客户端核对'}


@app.get('/api/alerts/settings')
def alert_settings():
    return alerts.settings()


@app.put('/api/alerts/settings')
def save_alert_settings(body: AlertSettings, request: Request):
    if not ipaddress.ip_address(request.client.host).is_loopback:
        raise HTTPException(403, '告警地址仅允许在本机配置')
    try:
        alerts.save(body.enabled, body.url.get_secret_value())
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {'ok': True}


# 仅在没有运行中模拟任务时重建连接，不自动恢复旧策略。
@app.post('/api/connection')
@serialized
def connect():
    if store.rows(
        "SELECT id FROM tasks WHERE kind='simulation' AND status IN ('queued','starting','running','stopping')"
    ):
        raise HTTPException(409, '请先停止模拟策略，再重新连接账户')
    app.state.manager.reconnect()
    return {'ok': True}


# 仅接受本机提交的快期凭据，并以系统加密方式保存。
@app.post('/api/credentials')
@serialized
def credentials(body: Credentials, request: Request):
    if not ipaddress.ip_address(request.client.host).is_loopback:
        raise HTTPException(403, '账户凭据请在本机浏览器设置')
    if store.rows("SELECT id FROM tasks WHERE status IN ('queued','starting','running','stopping')"):
        raise HTTPException(409, '请先停止运行任务，再更换快期账户')
    if not body.password.get_secret_value():
        raise HTTPException(400, '请填写快期账户密码')
    save_credentials(body.username.strip(), body.password.get_secret_value())
    app.state.manager.reconnect()
    return {'ok': True}


# 提供独立实盘快照和脱敏账户标识，不返回资金账号或密码。
@app.get('/api/live/account')
def live_account():
    b = store.meta('live_broker', {'state': 'disconnected', 'account_type': 'TqAccount'})
    return {
        **b,
        'stale': time.time() - b.get('updated_at', 0) > 10,
        'profile': store.meta('live_profile', {}),
        'configured': LIVE_FILE.exists(),
        'active_task_count': store.active_count('live'),
        'halted': runtime_health.halt_path('live_broker').exists(),
    }


# 更换实盘凭据前检查活动任务，配置变更会生成新的账户标识。
@app.post('/api/live/credentials')
@serialized
def live_credentials(body: LiveCredentials, request: Request):
    if not ipaddress.ip_address(request.client.host).is_loopback:
        raise HTTPException(403, '实盘凭据仅允许在本机浏览器设置')
    if store.rows(
        "SELECT id FROM tasks WHERE kind='live' AND status IN ('queued','starting','running','stopping')"
    ):
        raise HTTPException(409, '请先停止实盘策略，再更换账户')
    if not CREDENTIAL_FILE.exists():
        raise HTTPException(409, '请先配置快期认证账户')
    if not body.password.get_secret_value() or not body.account_id.strip() or not body.broker_id.strip():
        raise HTTPException(400, '请完整填写期货公司、资金账号和交易密码')
    if not body.connect and store.meta('live_broker', {}).get('state') not in (
        None,
        'failed',
        'disconnected',
    ):
        raise HTTPException(409, '当前观察会话仍在使用，请使用保存并连接')
    # Never persist broker passwords or full account identifiers in the research DB.
    broker, number = body.broker_id.strip(), body.account_id.strip()
    identity = audit_identity('live', {}, dict(broker_id=broker, account_id=number))
    previous = LIVE_FILE.read_bytes() if LIVE_FILE.exists() else None
    key = save_live(broker, number, body.password.get_secret_value())
    try:
        store.put(
            'live_profile',
            dict(key=key, identity=identity, broker_id=broker, account_mask='****' + number[-4:]),
        )
    except BaseException:
        # 恢复旧密文。断电或恢复失败时，登录前仍须校验密文内版本和身份。
        if previous is not None:
            rollback = LIVE_FILE.with_suffix('.rollback')
            rollback.write_bytes(previous)
            rollback.replace(LIVE_FILE)
        raise
    if body.connect:
        app.state.manager.reconnect_live()
    else:
        store.put('live_broker', dict(state='disconnected', updated_at=time.time()))
    return {'ok': True}


# 用户明确请求后才连接实盘，连接本身不启动策略。
@app.post('/api/live/connection')
@serialized
def live_connect():
    if store.rows(
        "SELECT id FROM tasks WHERE kind='live' AND status IN ('queued','starting','running','stopping')"
    ):
        raise HTTPException(409, '请先停止实盘策略，再重新连接账户')
    if (
        not LIVE_FILE.exists()
        or not CREDENTIAL_FILE.exists()
        or not store.meta('live_profile', {}).get('key')
    ):
        raise HTTPException(409, '请先在本机配置实盘账户及快期认证')
    app.state.manager.reconnect_live()
    return {'ok': True}


# 汇总平台版本、SDK兼容状态及本机访问地址。
@app.get('/api/settings')
def settings():
    return {
        'version': VERSION,
        'sdk_version': version('tqsdk'),
        'verified_sdk': SDK_VERSION,
        'credentials_configured': CREDENTIAL_FILE.exists(),
        'addresses': addresses() if os.environ.get('QUANT_LAN_READONLY') == '1' else [],
        'port': int(os.environ.get('QUANT_PORT', '8765')),
        'data_path': str(DATA),
        'strategy_path': str(registry.PLUGINS),
        # 仅导出启动所需路径和端口，禁止透传进程环境、账户信息或本机密钥。
        'mcp': {
            'command': str(ROOT / '.venv' / 'Scripts' / 'python.exe'),
            'args': ['-I', '-B', str(ROOT / 'scripts' / 'qingxu_mcp.py')],
            'env': {
                'QUANT_PORT': str(int(os.environ.get('QUANT_PORT', '8765'))),
                'QUANT_LOCAL_DIR': str(LOCAL),
                'QUANT_DATA_DIR': str(DATA),
            },
        },
        'mode': 'TqKq',
        'sdk_compatible': version('tqsdk') == SDK_VERSION,
    }


# 一致性复制数据库并打包策略，排除凭据文件。
@app.get('/api/backup')
def backup():
    folder = DATA / 'backups'
    folder.mkdir(exist_ok=True)
    name = 'qingxu-' + time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:6]
    dbpath = folder / (name + '.sqlite3')
    with (
        closing(sqlite3.connect(DATA / 'platform.sqlite3')) as source,
        closing(sqlite3.connect(dbpath)) as destination,
    ):
        source.backup(destination)
    archive = folder / (name + '.zip')
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as z:
        z.write(dbpath, 'platform.sqlite3')
        audit_copy = folder / (name + '-audit.sqlite3')
        if (DATA / 'audit.sqlite3').exists():
            with (
                closing(sqlite3.connect(DATA / 'audit.sqlite3', timeout=0.2)) as source,
                closing(sqlite3.connect(audit_copy)) as destination,
            ):
                source.backup(destination)
            z.write(audit_copy, 'audit.sqlite3')
        for path in registry.PLUGINS.glob('*.py'):
            z.write(path, 'strategies/' + path.name)
    with zipfile.ZipFile(archive, 'a', zipfile.ZIP_DEFLATED) as z:
        checksums = {}
        for entry in z.namelist():
            with z.open(entry) as stream:
                checksums[entry] = hashlib.file_digest(stream, 'sha256').hexdigest()
        with closing(sqlite3.connect(dbpath)) as frozen:
            pending = [
                dict(id=tid, kind=kind, status=status)
                for tid, kind, status in frozen.execute(
                    "SELECT id,kind,status FROM tasks WHERE status IN ('queued','starting','running','stopping') ORDER BY id"
                )
            ]
        z.writestr(
            'manifest.json',
            json.dumps(
                dict(
                    format='qingxu-v1',
                    version=VERSION,
                    sdk=version('tqsdk'),
                    created_at=time.time(),
                    pending=pending,
                    sha256=checksums,
                )
            ),
        )
    dbpath.unlink()
    audit_copy.unlink(missing_ok=True)
    return FileResponse(archive, media_type='application/zip', filename=archive.name)


# 核对仅本机持有的控制令牌，再请求服务优雅退出。
@app.post('/api/internal/shutdown')
async def shutdown(request: Request):
    token = (LOCAL / 'control.token').read_text(encoding='utf-8')
    if not ipaddress.ip_address(request.client.host).is_loopback or not hmac.compare_digest(
        request.headers.get('x-control-token', ''), token
    ):
        raise HTTPException(403, '仅本机控制脚本可关闭系统')
    if shutdown_callback:
        asyncio.get_running_loop().call_later(0.5, shutdown_callback)
    return {'ok': True, 'message': '正在停止任务、撤销本策略挂单并保存状态；快期持仓将保留'}


# 回测目录保留历史合约，模拟与实盘只展示未到期实际合约。
@app.get('/api/contracts')
def contracts(kind: str = 'simulation'):
    if kind not in ('backtest', 'simulation', 'live'):
        raise HTTPException(400, '不支持的合约查询类型')
    catalog = store.meta('contracts', {})
    records = catalog.get('records', [])
    if kind != 'backtest':
        records = [r for r in records if r.get('expired') is False]
    return {
        **catalog,
        'records': records,
        'kind': kind,
        'stale': time.time() - catalog.get('updated_at', 0) > 86400,
        'status': store.meta('contracts_state', {'state': 'waiting'}),
        'broker_state': store.meta('broker', {}).get('state', 'disconnected'),
    }


# 请求现有模拟连接异步刷新目录，不额外建立交易账户。
@app.post('/api/contracts/refresh')
def refresh_contracts():
    broker = store.meta('broker', {})
    if broker.get('state') != 'connected' or time.time() - broker.get('updated_at', 0) > 10:
        raise HTTPException(409, '请先在系统设置中连接快期账户，再刷新合约目录')
    store.put('contracts_requested', time.time())
    return {'ok': True}


if (ROOT / 'web' / 'dist').exists():
    app.mount('/', StaticFiles(directory=ROOT / 'web' / 'dist', html=True), name='web')
