"""按原生公开订阅请求控制容量；不修改SDK私有订阅字典，不伪造退订。"""

MAX_PERIOD = 28 * 86400


def validate_period(seconds: int) -> int:
    if type(seconds) is not int or not 1 <= seconds <= MAX_PERIOD or (seconds > 86400 and seconds % 86400):
        raise ValueError("周期须为1秒至1天，超过1天须为整日且最多28天")
    return seconds


class SubscriptionBudget:
    MAX_SERIALS = 24
    MAX_ROWS = 60000
    MAX_QUOTES = 64

    def __init__(self):
        self.serials = {}
        self.quotes = set()

    def reserve(self, kind, symbol, period=0, length=200, adj=None):
        symbols = tuple(symbol) if isinstance(symbol, (list, tuple)) else (symbol,)
        if not symbols or len(symbols) > 8 or any(not isinstance(s, str) for s in symbols):
            raise ValueError('订阅合约列表无效或超过8个')
        if type(length) is not int or not 1 <= length <= 10000:
            raise ValueError('滚动数据长度须为1至10000')
        key = (kind, symbols, period, length, adj)
        count = length * len(symbols)
        if key not in self.serials and (
            len(self.serials) >= self.MAX_SERIALS or sum(self.serials.values()) + count > self.MAX_ROWS
        ):
            raise RuntimeError(
                '检测到订阅容量超限：每任务最多24组序列、60000个合约数据行，请减少订阅或预热长度'
            )
        self.quote(symbols)
        existed = key in self.serials
        self.serials[key] = count
        return key, existed

    def quote(self, symbols):
        symbols = tuple(symbols) if isinstance(symbols, (list, tuple)) else (symbols,)
        if len(self.quotes | set(symbols)) > self.MAX_QUOTES:
            raise RuntimeError('检测到订阅容量超限：每任务最多64个行情合约')
        self.quotes.update(symbols)

    def summary(self):
        return {
            'serials': len(self.serials),
            'requested_rows': sum(self.serials.values()),
            'quote_symbols': len(self.quotes),
            'max_serials': self.MAX_SERIALS,
            'max_rows': self.MAX_ROWS,
            'max_quotes': self.MAX_QUOTES,
            'release': '任务结束关闭整个SDK会话；重复相同订阅由SDK复用，不操作私有字典退订',
        }
