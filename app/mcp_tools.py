"""本机调试工具白名单。复用青序业务校验，禁止任意路由、脚本执行、账户连接和交易指令。"""

import json
import re
from functools import lru_cache
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import Field, validate_call

from . import registry
from . import server as api
from .adapters import sdk_reference
from .studies import datasets, experiments, reports, shadow

Account = Literal['simulation', 'live']
Mode = Literal['backtest', 'simulation', 'live']
Offset = Annotated[int, Field(ge=0)]
Limit = Annotated[int, Field(ge=1, le=100)]
Symbol = Annotated[str, Field(pattern=r'^(SHFE|DCE|CZCE|INE|GFEX|CFFEX)\.[a-zA-Z]{1,4}[0-9]{3,4}$')]
Split = Literal['official', 'contract']


def select(row, keys):
    return {key: row[key] for key in keys.split() if key in row}


def page(rows, offset, limit):
    return dict(total=len(rows), offset=offset, items=rows[offset : offset + limit])


def check_source(source: str):
    """静态检查普通 Python、参数、合约行号及官方 SDK 签名，不运行源码。"""
    return api.check_source(api.SourceCheck(source=source))


def bind_source(source: str, symbol: Symbol, params: dict | None = None, split_mode: Split = 'official'):
    """离线预演参数与实际合约绑定，列出行情和交易目标。无需配置账户。"""
    return registry.binding_report(source, params or {}, symbol, split_mode)


@lru_cache(maxsize=1)
def sdk_entries():
    return sdk_reference.generate()['entries']


def sdk_search(query: str, offset: Offset = 0, limit: Limit = 12):
    """在安装版 TqSdk 公开接口中搜索名称和说明，返回签名及官方链接。"""
    return page(
        [
            select(x, 'path signature summary policy url')
            for x in sdk_entries()
            if query.lower() in (x['path'] + ' ' + x['summary']).lower()
        ],
        offset,
        limit,
    )


def experiment_windows(plan: experiments.Plan):
    """按本地参数矩阵计算训练、验证和样本外区间，不入队。"""
    return list(experiments.design(plan))


def dataset_replay(review: datasets.Review):
    """按可见时间核对导入的研究 JSON 快照、修订与结算价差，不采集行情。"""
    return datasets.review(review)


def risk_validate(settings: dict):
    """仅校验账户风险参数并展示有效配置，不保存或变更阈值。"""
    return api.risk.validate(api.RiskSettings(**settings).model_dump())


def platform_settings():
    """读取服务及 SDK 版本和兼容状态，不返回地址、本机路径或凭据。"""
    return select(api.settings(), 'version sdk_version verified_sdk sdk_compatible mode port')


def diagnostics():
    """核对调度、监督、告警、日志健康、观察进程及任务心跳。"""
    return api.diagnostics()


def logs(level: Literal['', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'] = '', query: str = '', limit: Limit = 30):
    """筛选结构化系统日志，返回时间、代号、位置和任务编号，不读取原始输出。"""
    return [
        select(
            x,
            'id time level code task_id event_id order_id phase locations exception_type reason_code kind symbol seconds target volume direction offset price',
        )
        for x in api.system_logs(level, query, limit)
    ]


def capabilities(kind: Account = 'simulation'):
    """查询已有账户能力标记、连接与过期状态，不发起连接。"""
    return api.current_capabilities(kind)


def contracts(kind: Mode = 'simulation', search: str = '', offset: Offset = 0, limit: Limit = 30):
    """按合约代码搜索本机已有目录，包含过期标记和分页，不刷新订阅。"""
    data = api.contracts(kind)
    rows = [x for x in data['records'] if search.lower() in x['instrument_id'].lower()]
    return {**select(data, 'updated_at stale broker_state'), **page(rows, offset, limit)}


def templates():
    """列出模板、参数、周期、默认合约和版本号。"""
    return api.templates()


def strategies():
    """列出已保存的策略实例、启用状态与参数。"""
    return api.strategies()


def code_catalog():
    """列出源码版本和静态检查状态，含解析失败的文件。"""
    return api.code_files()


def code_versions(plugin: str):
    """查看指定模板历史版本编号及时间，不返回源码和提交备注。"""
    code = api.get_code(plugin)
    return dict(
        revision=code['revision'], versions=[select(x, 'id revision created') for x in code['versions']]
    )


def code_inspect(plugin: str, version_id: str = ''):
    """检查当前或历史源码，返回行号、参数、SDK 调用和版本摘要。"""
    data = api.code_history(plugin, version_id) if version_id else api.get_code(plugin)
    return dict(revision=data['revision'], check=check_source(data['source']))


def template_binding(plugin: str, symbol: Symbol, params: dict | None = None, split_mode: Split = 'official'):
    """用服务端模板预演合约替换、依赖识别和调仓目标，不执行策略。"""
    return bind_source(api.get_code(plugin)['source'], symbol, params, split_mode)


def task_preview(
    strategy_id: str,
    symbol: Symbol,
    kind: Mode = 'backtest',
    bar_seconds: int = 60,
    split_mode: Split = 'official',
):
    """调用平台启动前检查。实盘仅预览，确认令牌不返回，不能创建任务。"""
    body = api.Run(
        strategy_id=strategy_id, kind=kind, symbol=symbol, bar_seconds=bar_seconds, split_mode=split_mode
    )
    if kind == 'live':
        body.account_key = api.live_account()['profile'].get('key', '')
        return select(api.live_preview(body), 'binding bar source params risk')
    return api.research_preview(body)


def task_summary(row):
    return {
        **select(row, 'id kind status created updated location command'),
        'config': select(
            row['config'],
            'strategy_id name plugin symbol params bar_seconds start end app_version sdk_version config_sha256',
        ),
        'result': select(
            row['result'], 'fault updated_at target trade_count signal_count statistics waiting_market'
        ),
    }


def tasks(
    kind: Literal['all', 'backtest', 'simulation', 'live'] = 'all',
    location: Literal['active', 'archived', 'trash'] = 'active',
    offset: Offset = 0,
    limit: Limit = 25,
):
    """分页查看当前、归档或回收站任务，可按模式筛选。offset 从零开始。"""
    return [task_summary(t) for t in api.tasks(location, kind, offset)[:limit]]


def task_detail(task_id: str):
    """任务诊断，含快照版本、持仓、行情、订阅、绑定、执行和依赖变化。"""
    row = api.get_task(task_id)
    return {
        **task_summary(row),
        'auto_resume': row['config'].get('auto_resume', 'off'),
        'resume_from': row['config'].get('resume_from'),
        'binding': row['config'].get('binding'),
        'changed_dependencies': row['changed_dependencies'],
        'detail': select(
            row['result'],
            'position account quote subscriptions execution research_assumptions sim_costs market_state recheck_pending target_gap target_stats timeframes quote_updates checkpoint',
        ),
    }


def task_series(
    task_id: str,
    section: Literal[
        'orders', 'trades', 'signals', 'equity', 'candles', 'daily', 'recoveries', 'order_context'
    ],
    offset: Offset = 0,
    limit: Limit = 30,
):
    """分段读取任务委托、成交、目标、权益、K线、日结或恢复过程。"""
    rows = api.get_task(task_id)['result'].get(section, [])
    if isinstance(rows, dict):
        rows = list(rows.items())
    return page(rows, offset, limit)


def task_check(task_id: str):
    """核对任务的已有账户记录，不解除占用、不标记已复核。"""
    return api.check_task_account(task_id)


def task_binding_diff(task_id: str):
    """用历史主文件离线重算当前规则，诊断预览格式、合约和依赖差异。"""
    task = api.store.task(task_id)
    if not task:
        raise HTTPException(404, '任务不存在')
    config = task['config']
    old = config.get('binding', {})
    current = registry.binding_report(
        config['snapshot']['source'], config['params'], config['symbol'], config.get('split_mode', 'official')
    )
    return dict(
        legacy='contracts' not in old,
        changed=sorted(k for k in current if current[k] != old.get(k)),
        saved=old,
        current=current,
    )


def live_readiness():
    """查看实盘验收、自动恢复风险和对账摘要，不连接账户或授权交易。"""
    return api.live_readiness()


def account_snapshot(kind: Account = 'simulation'):
    """读取已缓存的账户权益、持仓、挂单、时间及过期标记。不会登录。"""
    data = api.live_account() if kind == 'live' else api.account()
    return select(data, 'state account_type updated_at stale account positions orders active_task_count')


def risk_settings(kind: Account = 'simulation'):
    """读取当前账户的开仓保护与额度。"""
    return api.risk_settings(kind)


def reconciliation(kind: Account = 'simulation'):
    """查询账户差异、交易日汇总与人工复核历史，不写入处置。"""
    return api.reconciliation_state(kind)


def audit(kind: Account = 'simulation', task_id: str = '', order_id: str = '', limit: Limit = 40):
    """按任务或真实委托号查询独立审计账本。"""
    return api.audit_records(kind, task_id, order_id)[:limit]


def order_timeline(seq: int, task_view: bool = False, after: Offset = 0):
    """从审计流水编号查看委托时间线或任务风险回放。"""
    return api.audit_order(seq, task_view, after)


def simulation_evidence():
    """查询快期模拟候选版观察天数、间断和待核对项。"""
    return api.simulation_evidence()


def alert_status():
    """查询告警开关和投递状态，不获取通知地址或发送通知。"""
    return api.alert_settings()


def study_report(study: reports.Study):
    """从已有任务生成收益归因、压力试算、参数比较和组合报告。"""
    return select(api.study_report(study), 'version rows groups account portfolio folds sha256')


def shadow_portfolio(budget: shadow.Budget):
    """使用已有模拟快照做只读组合敞口和压力预算试算。"""
    return api.risk_observation(budget)


def experiment_preview(plan: experiments.Plan):
    """服务端预览参数矩阵、冻结版本和订阅。始终清除提交确认值，不入队。"""
    return api.plan_backtests(plan.model_copy(update={'confirmation': ''}))


def save_draft(plugin: str, source: str, base_revision: str | None = None):
    """只在 draft_ 前缀下保存策略，更新须提供当前版本。不执行代码。"""
    registry.check_name(plugin)
    if not plugin.startswith('draft_') or any(
        s['plugin'].casefold() == plugin.casefold() and s['enabled'] for s in api.strategies()
    ):
        raise ValueError('仅允许未启用的草稿')
    saved = api.save_code(
        plugin, api.SourceSave(source=source, base_revision=base_revision, message='MCP 草稿')
    )
    return select(saved, 'plugin revision')


def create_strategy(name: str, plugin: str, params: dict):
    """创建停用的策略配置，启用和运行需在网页确认。"""
    return api.add_strategy(api.Strategy(name=name, plugin=plugin, params=params, enabled=False))


def archive_record(task_id: str, action: Literal['archive', 'restore']):
    """归档或恢复记录位置，不重启任务，不删除历史。"""
    return api.move_task_record(task_id, api.RecordMove(action=action))


LOCAL_TOOLS = (check_source, bind_source, sdk_search, experiment_windows, dataset_replay, risk_validate)
READ_TOOLS = (
    platform_settings,
    diagnostics,
    logs,
    capabilities,
    contracts,
    templates,
    strategies,
    code_catalog,
    code_versions,
    code_inspect,
    template_binding,
    task_preview,
    tasks,
    task_detail,
    task_series,
    task_check,
    task_binding_diff,
    live_readiness,
    account_snapshot,
    risk_settings,
    reconciliation,
    audit,
    order_timeline,
    simulation_evidence,
    alert_status,
    study_report,
    shadow_portfolio,
    experiment_preview,
)
EDIT_TOOLS = (save_draft, create_strategy, archive_record)
REMOTE = {fn.__name__: validate_call(fn) for fn in READ_TOOLS + EDIT_TOOLS}
PRIVATE = re.compile(
    r'password|secret|token|credential|webhook|account_id|user_id|auth_code|access_key|investor_id|login_name|broker_id|identity|account_key|username|profile|confirmation|console|last_msg|note|raw_text',
    re.I,
)


def clean(obj):
    """递归丢弃敏感键及自由输入，不把源码、确认值或原始异常带给模型。"""
    if isinstance(obj, dict):
        return {
            k: clean(v)
            for k, v in obj.items()
            if not PRIVATE.search(k)
            and k not in ('source', 'archive', 'message', 'error', 'confirmed', 'digest')
        }
    if isinstance(obj, (list, tuple)):
        return [clean(x) for x in obj]
    return obj


def invoke(name, arguments):
    if name not in REMOTE:
        raise HTTPException(403, 'MCP 工具未开放')
    try:
        result = clean(REMOTE[name](**arguments))
        if len(json.dumps(result, ensure_ascii=False, allow_nan=False)) > 150000:
            raise HTTPException(413, '结果过大，请缩小范围')
        return result
    except (ValueError, TypeError, KeyError, FileNotFoundError):
        raise HTTPException(400, '参数或数据不符合工具要求') from None
