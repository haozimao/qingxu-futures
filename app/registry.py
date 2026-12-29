"""原生Python策略目录：静态读取源码，网页检查和保存绝不执行策略。"""

import ast
import hashlib
import math
import re

from . import research
from .paths import PLUGINS
from .subscriptions import validate_period


class SourceError(ValueError):
    def __init__(self, message, line=1, column=1):
        super().__init__(message)
        self.line, self.column = line, column


def revision(source):
    """源码摘要用于版本记录和并发修改校验。"""
    return hashlib.sha256(source.encode('utf-8')).hexdigest()[:12]


def check_name(name):
    if not re.fullmatch('[a-z][a-z0-9_]{0,50}', name):
        raise ValueError('文件名须以小写字母开头，只含小写字母、数字和下划线，最长51位')
    return name


def parse(source):
    """允许官方脚本的循环、类、函数及顶层SDK调用，不要求平台回调。"""
    if len(source.encode('utf-8')) > 128000:
        raise SourceError('策略源码不能超过128KB')
    try:
        tree = ast.parse(source, filename='strategy.py')
        compile(tree, 'strategy.py', 'exec')
    except SyntaxError as exc:
        raise SourceError(exc.msg, exc.lineno or 1, exc.offset or 1) from None
    for node in tree.body:
        names = [t.id for t in getattr(node, 'targets', []) if isinstance(t, ast.Name)]
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.append(node.target.id)
        if 'SPEC' in names:
            raise SourceError('旧托管格式已经停用，请改为普通天勤Python脚本', node.lineno)
    return tree


def _literal(node):
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError):
        return None


def import_offset(source):
    """编辑器插入导入时保留模块说明与__future__的Python规定位置。"""
    tree = ast.parse(source)
    line = 0
    for index, node in enumerate(tree.body):
        if (
            index == 0
            and isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            line = node.end_lineno
        elif isinstance(node, ast.ImportFrom) and node.module == '__future__':
            line = node.end_lineno
        else:
            break
    return sum(len(item) for item in source.splitlines(keepends=True)[:line])


CONTROLLERS = {'TargetPosTask', 'TargetPosScheduler', 'Twap'}
TRADING = CONTROLLERS | {'insert_order'}


def contract_args(tree):
    """统一识别官方位置参数、关键字参数和调仓工具别名。"""
    aliases = {
        a.asname or a.name: a.name
        for n in ast.walk(tree)
        if isinstance(n, ast.ImportFrom) and (n.module or '').startswith('tqsdk')
        for a in n.names
        if a.name in CONTROLLERS
    }
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        name = getattr(call.func, 'attr', getattr(call.func, 'id', ''))
        name = aliases.get(name, name)
        if name not in TRADING and name not in (
            'get_position',
            'get_quote',
            'get_kline_serial',
            'get_tick_serial',
        ):
            continue
        index = int(name in CONTROLLERS)
        arg = (
            call.args[index]
            if len(call.args) > index
            else next((k.value for k in call.keywords if k.arg == 'symbol'), None)
        )
        if arg is not None:
            yield name, arg
        elif name in TRADING:
            # *args / **kwargs 中的交易合约需要人工核对，不能误报为没有调用。
            yield name, call


def symbol_args(tree):
    for name, arg in contract_args(tree):
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            yield name, arg


def contract_review(tree, symbol=None):
    """编辑时提示固定合约，启动时只拒绝可确定的冲突。局部变量留给运行时核对。"""
    names = {}
    nested = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            nested.update(ast.walk(node))
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name):
                    names[target.id] = _literal(node.value) if target.id not in names else None
    contracts = {}
    warnings = []
    for name, arg in contract_args(tree):
        if isinstance(arg, ast.Name):
            value = None if arg in nested else names.get(arg.id)
        else:
            value = _literal(arg)
        if name in TRADING or name == 'get_position':
            contracts.setdefault(name, set()).add(value if isinstance(value, str) else '动态')
        if not isinstance(value, str):
            continue
        if symbol is None:
            if isinstance(arg, ast.Name) and arg.id.lower() == 'symbol':
                continue
            message = f'{name} 使用固定合约 {value or "空值"}，如需跟随启动选择，请共用顶部 SYMBOL。辅助行情可保留。'
            warnings.append(dict(line=arg.lineno, column=1, message=message, severity='warning'))
        elif not value or ((name in TRADING or name == 'get_position') and value != symbol):
            raise SourceError(
                f'第{arg.lineno}行 {name} 合约 {value or "为空"} 与所选 {symbol} 不一致，请在脚本开头声明 SYMBOL 并统一引用',
                arg.lineno,
            )
    return {k: sorted(v) for k, v in contracts.items()}, warnings


def inspect_source(source):
    """从普通赋值及文档字符串生成网页信息，不执行源码和用户函数。"""
    tree = parse(source)
    doc = (ast.get_docstring(tree) or '天勤原生策略').splitlines()
    result = {
        'engine': 'tqsdk',
        'name': doc[0].strip()[:60] or '天勤原生策略',
        'version': revision(source),
        'category': '天勤原生Python',
        'description': '\n'.join(doc[1:]).strip(),
        'limitations': '原生天勤脚本；账户及运行模式由本次启动配置确定。',
        'parameters': {},
        'guards': [],
        'script_symbol': None,
    }
    lines = source.splitlines()
    parameter_section = True
    for node in tree.body:
        targets = (
            node.targets
            if isinstance(node, ast.Assign)
            else [node.target]
            if isinstance(node, ast.AnnAssign)
            else []
        )
        if len(targets) != 1 or not isinstance(targets[0], ast.Name):
            continue
        if node.value is None:
            continue  # 普通Python允许仅声明类型、不提供初值。
        key, value = targets[0].id, _literal(node.value)
        if any(isinstance(item, ast.Call) for item in ast.walk(node.value)):
            parameter_section = False
        if not parameter_section:
            continue
        if key.lower() == 'symbol' and isinstance(value, str):
            result['script_symbol'] = value
        elif key.lower() == 'bar_seconds' and type(value) is int:
            try:
                validate_period(value)
            except ValueError:
                raise SourceError('BAR_SECONDS须为SDK支持的K线秒数', node.lineno)
            result['bar_seconds'] = value
        elif not key.startswith('_') and type(value) in (int, float) and math.isfinite(value):
            if len(result['parameters']) >= 30:
                continue
            comment = lines[node.lineno - 1].partition('#')[2].strip()
            result['parameters'][key] = {
                'label': comment[:80] or key,
                'default': value,
                'type': 'int' if type(value) is int else 'float',
                'min': min(-1000000, value),
                'max': max(1000000, value),
            }
    # 识别普通Python的简单参数判断，复杂校验仍按原脚本执行。
    for node in tree.body:
        if isinstance(node, ast.If) and len(node.body) == 1 and isinstance(node.body[0], ast.Raise):
            exc = node.body[0].exc
            if isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name) and exc.func.id == 'ValueError':
                message = _literal(exc.args[0]) if exc.args else '策略参数无效'
                result['guards'].append(
                    {
                        'expression': ast.unparse(node.test),
                        'message': message if isinstance(message, str) else '策略参数无效',
                    }
                )
    if result['script_symbol'] is None:
        literals = list(symbol_args(tree))
        trading = {node.value for name, node in literals if name in TRADING}
        choices = trading or {node.value for name, node in literals}
        if len(choices) == 1:
            value = next(iter(choices))
            if not value.startswith('KQ.'):
                result['script_symbol'] = value
    return result


def _guard_value(node, values):
    """只解释参数名、字面量与比较，不调用用户函数。"""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return values[node.id]
    if isinstance(node, ast.Compare):
        left = _guard_value(node.left, values)
        for op, right_node in zip(node.ops, node.comparators):
            right = _guard_value(right_node, values)
            checks = {
                ast.Lt: lambda: left < right,
                ast.LtE: lambda: left <= right,
                ast.Gt: lambda: left > right,
                ast.GtE: lambda: left >= right,
                ast.Eq: lambda: left == right,
                ast.NotEq: lambda: left != right,
            }
            if type(op) not in checks:
                raise KeyError()
            if not checks[type(op)]():
                return False
            left = right
        return True
    if isinstance(node, ast.BoolOp):
        items = [_guard_value(item, values) for item in node.values]
        return all(items) if isinstance(node.op, ast.And) else any(items)
    raise KeyError()


def validate_spec(spec, params):
    """网页参数只覆盖已识别的普通数字常量，其余Python逻辑保持原样。"""
    fields = spec['parameters']
    if set(params) - set(fields):
        raise ValueError('包含未知策略参数，请重新调整参数配置')
    values = {}
    for key, field in fields.items():
        value = params.get(key, field['default'])
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError(field['label'] + '必须是有限数值')
        if field.get('type', 'int') == 'int' and int(value) != value:
            raise ValueError(field['label'] + '必须为整数')
        if not field['min'] <= value <= field['max']:
            raise ValueError(field['label'] + '超出允许范围')
        values[key] = int(value) if field.get('type', 'int') == 'int' else float(value)
    for rule in spec.get('guards', []):
        try:
            invalid = _guard_value(ast.parse(rule['expression'], mode='eval').body, values)
        except (KeyError, TypeError, ValueError):
            continue
        if invalid:
            raise ValueError(rule['message'])
    return values


def bind_source(source: str, params: dict, symbol: str, *, legacy_spec=None) -> str:
    """只替换本次选中的常量，生成保留注释、可以独立运行的普通Python副本。"""
    tree, spec = parse(source), inspect_source(source)
    values = validate_spec(spec, params)
    replacements = []
    declarations = {}
    symbol_node = None
    for node in tree.body:
        targets = (
            node.targets
            if isinstance(node, ast.Assign)
            else [node.target]
            if isinstance(node, ast.AnnAssign)
            else []
        )
        if len(targets) != 1 or not isinstance(targets[0], ast.Name) or node.value is None:
            continue
        if any(isinstance(item, ast.Call) for item in ast.walk(node.value)):
            break
        if targets[0].id.lower() == "symbol" and isinstance(_literal(node.value), str):
            symbol_node = node.value
        if targets[0].id in values and type(_literal(node.value)) in (int, float):
            declarations[targets[0].id] = node.value
    replacements.extend((node, repr(values[key])) for key, node in declarations.items())
    # 旧任务导出沿用冻结时的主合约推断，当时空值不绑定、计划工具不替换。
    original = spec.get('script_symbol') if legacy_spec is None else legacy_spec.get('script_symbol') or None
    if original is not None and symbol != original:
        if symbol_node is not None:
            replacements.append((symbol_node, repr(symbol)))
        else:
            # 仅绑定官方接口的合约实参，不改写日志、其他变量和比较条件。
            replacements.extend(
                (arg, repr(symbol))
                for name, arg in symbol_args(tree)
                if arg.value == original
                and (legacy_spec is None or name not in ('TargetPosScheduler', 'Twap'))
            )
    data, starts = source.encode('utf-8'), [0]
    for line in data.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    edits = [
        (
            starts[node.lineno - 1] + node.col_offset,
            starts[node.end_lineno - 1] + node.end_col_offset,
            value.encode('utf-8'),
        )
        for node, value in replacements
    ]
    for start, end, value in sorted(edits, reverse=True):
        data = data[:start] + value + data[end:]
    result = data.decode('utf-8')
    compile(result, 'strategy.py', 'exec')
    return result


def binding_report(source: str, params: dict, symbol: str, split_mode: str) -> dict:
    """只解析绑定后主文件，不执行用户代码。无法解析的订阅必须单独核对。"""
    bound = bind_source(source, params, symbol)
    tree = parse(bound)
    contracts, _ = contract_review(tree, symbol)
    unresolved = any('动态' in items for items in contracts.values())
    names = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            names[node.targets[0].id] = _literal(node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            names[node.target.id] = _literal(node.value)
    quotes = set()
    dynamic = False
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        name = getattr(call.func, 'attr', getattr(call.func, 'id', ''))
        if name not in ('get_kline_serial', 'get_quote', 'get_tick_serial', 'get_quote_list'):
            continue
        arg = (
            call.args[0]
            if call.args
            else next((k.value for k in call.keywords if k.arg in ('symbol', 'symbols')), None)
        )
        items = arg.elts if isinstance(arg, (ast.List, ast.Tuple)) else [arg]
        for item in items:
            value = names.get(item.id) if isinstance(item, ast.Name) else _literal(item)
            if isinstance(value, str):
                if not value.strip():
                    raise SourceError(
                        f'第{item.lineno}行 {name} 行情合约为空，请核对 SYMBOL 和辅助合约', item.lineno
                    )
                quotes.add(value)
            else:
                dynamic = True
    report = dict(
        dependencies=research.dependencies(PLUGINS, tree),
        template=research.template(source),
        original=inspect_source(source)['script_symbol'],
        symbol=symbol,
        quotes=sorted(quotes),
        dynamic=dynamic,
        contracts=contracts,
        requires_review=bool(unresolved or dynamic or quotes - {symbol}),
        bound_source=hashlib.sha256(bound.encode()).hexdigest(),
        split_mode=split_mode,
    )
    report['digest'] = hashlib.sha256(
        repr((symbol, split_mode, report['bound_source'], report['dependencies'])).encode()
    ).hexdigest()
    return report


def templates():
    result = []
    for path in sorted(PLUGINS.glob('*.py')):
        if path.name.startswith('_'):
            continue
        try:
            result.append(template(path.stem))
        except (ValueError, OSError):
            continue
    return result


def template(name):
    check_name(name)
    path = PLUGINS / (name + '.py')
    if not path.exists():
        raise ValueError('策略文件不存在')
    source = path.read_text(encoding='utf-8')
    return {**inspect_source(source), 'plugin': name, 'revision': revision(source)}


def validate(name, params):
    return validate_spec(template(name), params)


def snapshot(name):
    check_name(name)
    source = (PLUGINS / (name + '.py')).read_text(encoding='utf-8')
    return {
        'spec': {**inspect_source(source), 'plugin': name, 'revision': revision(source)},
        'source': source,
    }
