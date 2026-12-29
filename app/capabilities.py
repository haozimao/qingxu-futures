"""只读能力清单：区分SDK接口、账户授权、平台支持和验证，不输出认证资料。"""

import time
from importlib.metadata import version

RULES = {
    'futures': ('商品期货行情与滚动K/Tick', 'futr', True, '原生订阅及历史回测已验证'),
    'indicators': ('MA、MACD等本地指标', None, True, '本机指标及策略测试已验证'),
    'backtest': ('TqSim历史回测', 'futr', True, '真实SDK历史回测已验证'),
    'simulation': ('TqKq主模拟账户', 'futr', True, '账户连接已验证；成交按独立验收记录'),
    'live': ('TqAccount期货实盘', None, True, '须核对期货公司、绑定账户及实际交易权限'),
    'download': ('日期区间数据下载', 'tq_dl', False, '当前托管任务不提供下载，不用回测绕过权限'),
    'trading_status': ('实时交易状态订阅', 'tq_trading_status', False, '不作为免费版必需接口'),
    'sdk_risk': ('SDK注册风控', 'tq_lc_rk', False, '平台使用独立自有风控'),
    'auxiliary': ('编号快期辅助账户', 'tq_ma', False, '当前托管使用主模拟账户'),
    'securities': ('证券行情与账户', 'sec', False, '不属于当前商品期货平台范围'),
    'multi_account': ('多账户与跨线程API副本', None, False, '当前任务限定单账户单会话'),
    'settlement': ('盘后结算查询', None, False, '独立结算工具，不在交易循环同步查询'),
    'scenario': ('场景与保证金试算', None, False, '独立研究，不代表柜台精确保证金或实际可开上限'),
}


def describe(auth=None, profile_key=''):
    """3.10.6适配只读取白名单feature布尔值，不请求到期日、不解析令牌。"""
    entries = []
    for key, (name, feature, supported, note) in RULES.items():
        permission = 'unknown'
        if key == 'indicators':
            permission = 'available'
        elif auth is not None and feature:
            try:
                permission = 'available' if auth._has_feature(feature) else 'unavailable'
            except (AttributeError, KeyError, TypeError):
                pass
        entries.append(
            {
                'id': key,
                'name': name,
                'sdk_exists': True,
                'permission': permission,
                'platform_supported': supported,
                'verification': note,
            }
        )
    return {
        'sdk_version': version('tqsdk'),
        'profile_key': profile_key,
        'checked_at': time.time() if auth is not None else None,
        'entries': entries,
        'note': '免费授权长期有效不代表专业版或全部接口已授权；实盘仍须验证具体柜台与账户。',
    }


def interface_policy(path):
    """供编辑器静态标注；实际账户权限由最近连接时的清单提供。"""
    if any(x in path for x in ('get_kline_data_series', 'get_tick_data_series', 'DataDownloader')):
        key = 'download'
    elif 'get_trading_status' in path:
        key = 'trading_status'
    elif 'add_risk_rule' in path or '.risk_rule.' in path:
        key = 'sdk_risk'
    elif any(x in path for x in ('TqMultiAccount', '.copy')):
        key = 'multi_account'
    elif 'get_settlement_info' in path:
        key = 'settlement'
    elif 'TqScenario' in path:
        key = 'scenario'
    elif 'Stock' in path or any(x in path for x in ('TqCtp', 'TqRohon', 'TqJees', 'TqYida', 'TqZq')):
        return {
            'capability': 'securities',
            'permission_note': '需要对应行情/柜台授权，当前任务不托管',
            'managed': False,
        }
    elif '.ta.' in path or '.tafunc.' in path:
        key = 'indicators'
    else:
        return {
            'capability': None,
            'permission_note': '按账户、合约及调用模式检查；公开接口不等于全部已验证',
            'managed': None,
        }
    _, feature, supported, note = RULES[key]
    return {
        'capability': key,
        'permission_note': (
            '需要额外权限 ' + feature + '；' if feature and key not in ('indicators',) else ''
        )
        + note,
        'managed': supported,
    }
