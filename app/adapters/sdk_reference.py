# 离线接口提示：读取已安装 SDK 的公开签名和说明，不连接交易账户。
"""Generate offline function hints from the exact locally installed SDK."""

import inspect
import json
import threading
import time
import uuid
from functools import lru_cache
from importlib import import_module
from importlib.metadata import version

from ..capabilities import interface_policy
from ..paths import DATA

MODULES = (
    'tqsdk',
    'tqsdk.api',
    'tqsdk.ta',
    'tqsdk.tafunc',
    'tqsdk.lib',
    'tqsdk.objs',
    'tqsdk.algorithm',
    'tqsdk.risk_rule',
    'tqsdk.tools',
    'tqsdk.exceptions',
)
LOCK = threading.Lock()
SCHEMA_VERSION = 4


# 整理单个公开接口的签名、说明及提示字段。
def entry(obj, path, kind, module):
    try:
        sig = inspect.signature(obj)
    except (TypeError, ValueError):
        sig = None
    params = []
    if sig:
        for p in sig.parameters.values():
            if p.name in ('self', 'cls'):
                continue
            params.append(
                {
                    'name': p.name,
                    'label': str(p),
                    'required': p.default is inspect.Parameter.empty
                    and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD),
                }
            )
    doc = inspect.getdoc(obj) or ''
    part = path.split('.')[1]
    page = (
        'tqsdk.' + part + '.html'
        if part in ('ta', 'tafunc', 'objs', 'lib', 'algorithm', 'risk_rule', 'api')
        else 'tqsdk.api.html'
        if part == 'TqApi'
        else 'index.html'
    )
    return {
        'path': path,
        'name': path.rsplit('.', 1)[-1],
        'module': module,
        'kind': kind,
        'signature': str(sig) if sig else '(...)',
        'parameters': params,
        'summary': doc.split('\n')[0][:300] if doc else 'SDK公开接口',
        'documentation': doc[:18000],
        'policy': interface_policy(path),
        'usage': 'indicator' if module in ('tqsdk.ta', 'tqsdk.tafunc') else 'reference',
        'url': 'https://doc.shinnytech.com/tqsdk/latest/reference/' + page,
    }


# 从已安装 SDK 生成提示目录，不触发账户登录。
def generate():
    items = {}
    modules = []
    for module_name in MODULES:
        try:
            module = import_module(module_name)
        except ImportError:
            continue
        modules.append(module_name)
        for name, obj in inspect.getmembers(module):
            if name.startswith('_') or not (inspect.isclass(obj) or inspect.isfunction(obj)):
                continue
            if not getattr(obj, '__module__', '').startswith('tqsdk'):
                continue
            path = module_name + '.' + name
            items[path] = entry(obj, path, 'class' if inspect.isclass(obj) else 'function', module_name)
            if inspect.isclass(obj):
                for method_name, method in inspect.getmembers(obj):
                    if method_name.startswith('_') or not callable(method):
                        continue
                    # Imported standard-library base methods are not SDK interfaces.
                    if getattr(method, '__module__', '').startswith('tqsdk'):
                        items[path + '.' + method_name] = entry(
                            method, path + '.' + method_name, 'method', module_name
                        )
    return {
        'schema_version': SCHEMA_VERSION,
        'sdk_version': version('tqsdk'),
        'generated_at': time.time(),
        'modules': modules,
        'entries': list(items.values()),
        'count': len(items),
        'source': '本机已安装天勤SDK的公开函数、类与方法签名及docstring，不联网、不登录账户',
    }


# 按 SDK 版本读取缓存，版本不匹配时重新提取公开接口。
@lru_cache(maxsize=1)
def reference():
    path = DATA / ('sdk-reference-' + version('tqsdk') + '.json')
    with LOCK:
        if path.exists():
            try:
                cached = json.loads(path.read_text(encoding='utf-8'))
                if cached.get('schema_version') == SCHEMA_VERSION:
                    return cached
            except (ValueError, OSError):
                pass
        result = generate()
        temp = path.with_suffix('.' + uuid.uuid4().hex + '.tmp')
        temp.write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
        temp.replace(path)
        return result


if __name__ == '__main__':
    r = reference()
    print('SDK', r['sdk_version'], 'public hints', r['count'], 'modules', len(r['modules']))
