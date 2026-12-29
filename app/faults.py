"""固定安全错误分类；不返回SDK原始认证响应、URL或任意异常内容。"""

import os
import traceback

from .adapters.tqsdk.capabilities import FAULT_CODES

CATALOG = {
    'fee_pending': (
        '成交手续费未核实，已拦截新增开仓',
        '核对本任务逐笔费用、挂单与持仓，账户总手续费不能代替逐笔回报',
    ),
    'intervention': ('外部交易或非预期撤单，策略已暂停', '请在交易客户端核对挂单、成交和持仓，勿重复下单'),
    'exit': ('独立平仓校验未通过', '核对原任务占用、交易时段、报价、实际持仓及挂单，确认前不要重复提交'),
    'sync': ('委托、成交与持仓超过30秒仍不一致', '核对同账户持仓与挂单，未确认前不要重发'),
    'sdk_risk': ('天勤风险规则拒绝', '核对 SDK 规则与原委托状态，不自动重发'),
    'sdk_context': ('SDK 会话上下文异常', '检查会话生命周期及异步任务退出状态'),
    'risk': ('开仓风控已拦截', '核对风险预算、挂单和成交后再决定是否启动'),
    'binding_version': (
        '主服务与任务进程的合约预览格式不一致',
        '策略未执行，请核对服务版本和活动任务，统一版本后重新预览',
    ),
    'binding': ('策略合约与确认范围不一致', '核对主文件行情、辅助合约及交易标的，重新预览'),
    'auth': ('快期认证失败', '请在本机系统设置核对快期凭据；反复重连不会修复错误密码'),
    'broker_login': ('期货账户登录或柜台接入失败', '核对期货公司、账户绑定、程序化接入和对应授权'),
    'permission': ('当前账户缺少接口或数据权限', '查看能力清单；不通过重启、换账户模式或回测绕过权限'),
    'network': ('网络连接异常', '核对网络、行情与交易连接，再检查实际挂单和持仓'),
    'timeout': ('数据或执行等待超时', '查看任务进度、订阅覆盖及账户委托，不把超时当作撤单成功'),
    'storage': ('磁盘或数据库不可用', '检查磁盘空间、文件权限及数据库锁，核对未确认委托'),
    'process': ('策略或SDK执行异常', '按文件行号检查系统日志，核对账户后创建新任务'),
}


def classify(exc):
    text = str(exc).lower()
    name = type(exc).__name__
    if name in FAULT_CODES:
        key = FAULT_CODES[name]
    elif '本任务成交手续费未核实' in text:
        key = 'fee_pending'
    elif '检测到外部委托、成交、非预期撤单或双向持仓' in text:
        key = 'intervention'
    elif '委托、成交与持仓30秒内未核对一致' in text:
        key = 'sync'
    elif text == '合约预览格式过旧':
        key = 'binding_version'
    elif text in (
        '当前休市或报价无效，未发出平仓委托',
        '原任务持仓占用或未确认委托有变，禁止平仓',
        '平仓确认失效或持仓发生变化，请重新核对',
        '独立平仓期间持仓或方向发生变化，禁止追加委托',
    ):
        return dict(code='exit', message=str(exc), next_step=CATALOG['exit'][1], exception_type=name)
    elif name == 'RiskRejected':
        key = 'risk'
    elif any(word in text for word in ('合约与本次', '行情合约超出预览范围', '合约绑定与已确认')):
        key = 'binding'
    elif any(x in text for x in ('用户权限认证失败', '认证失败', '不合法登录', 'invalid_grant')):
        key = 'auth'
    elif any(
        x in text
        for x in ('期货账户登录', '柜台', '不支持该期货公司', '添加期货账户', '交易登录', '登录失败')
    ):
        key = 'broker_login'
    elif any(x in text for x in ('专业版', '权限', '购买', '不支持查看交易状态')):
        key = 'permission'
    elif any(x in name.lower() for x in ('connection', 'websocket', 'network')):
        key = 'network'
    elif isinstance(exc, TimeoutError) or '超时' in text or 'timeout' in text:
        key = 'timeout'
    elif isinstance(exc, OSError) or any(x in text for x in ('database', '磁盘', '账本', '写入', '存储')):
        key = 'storage'
    else:
        key = 'process'
    message, next_step = CATALOG[key]
    frames = [
        frame
        for frame in traceback.extract_tb(exc.__traceback__)
        if os.path.basename(frame.filename) == 'strategy.py'
    ]
    location = f'策略第{frames[-1].lineno}行：' if frames else ''
    return {'code': key, 'message': location + message, 'next_step': next_step, 'exception_type': name}
