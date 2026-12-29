"""只读 AST 与锁定 SDK 的公开签名。仅提供调用诊断，不求值、不导入策略。"""

import ast
import inspect

import tqsdk
from tqsdk.algorithm import Twap

TOOLS = {obj.__name__: obj for obj in (tqsdk.TargetPosTask, tqsdk.TargetPosScheduler, Twap)}
METHODS = {
    name: obj for name, obj in inspect.getmembers(tqsdk.TqApi, inspect.isfunction) if not name.startswith('_')
}


def inspect_calls(source):
    nodes = list(ast.walk(ast.parse(source)))
    imports = {}
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.module in (
            'tqsdk',
            'tqsdk.api',
            'tqsdk.lib',
            'tqsdk.algorithm',
        ):
            imports.update({a.asname or a.name: a.name for a in node.names})
        if isinstance(node, ast.Import):
            imports.update({a.asname or a.name: 'tqsdk' for a in node.names if a.name == 'tqsdk'})

    def tool(expr):
        if isinstance(expr, ast.Name):
            return imports.get(expr.id)
        if (
            isinstance(expr, ast.Attribute)
            and isinstance(expr.value, ast.Name)
            and imports.get(expr.value.id) == 'tqsdk'
        ):
            return expr.attr
        return None

    sessions = set()
    for node in nodes:
        if isinstance(node, ast.withitem):
            name, value = node.optional_vars, node.context_expr
        elif isinstance(node, ast.Assign):
            name, value = node.targets[0], node.value
        else:
            continue
        if isinstance(name, ast.Name) and isinstance(value, ast.Call) and tool(value.func) == 'TqApi':
            sessions.add(name.id)
    result = []
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        method = (
            isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in sessions
        )
        name = func.attr if method else tool(func)
        if not method and name not in TOOLS:
            continue
        obj = (METHODS if method else TOOLS).get(name)
        state = 'unknown'
        signature = ''
        if obj:
            sig = inspect.signature(obj)
            signature = str(sig)
            if any(isinstance(a, ast.Starred) for a in node.args) or any(
                k.arg is None for k in node.keywords
            ):
                state = 'dynamic'
            else:
                try:
                    sig.bind(*([None] * int(method)), *node.args, **{k.arg: None for k in node.keywords})
                    state = 'ok'
                except TypeError:
                    state = 'invalid'
        result.append(dict(line=node.lineno, name=name, state=state, signature=signature))
    return sorted(result, key=lambda x: x['line'])
