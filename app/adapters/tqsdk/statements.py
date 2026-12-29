"""通过天勤官方解析器读取单账户人民币结算单，限定字段并转换为期货核对数据。"""

import hashlib
import math
import re
from datetime import date


def decode(raw):
    for encoding in ('utf-8-sig', 'gb18030'):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeError:
            continue
    else:
        raise ValueError('无法识别结算单编码')
    return encoding, text


def number(value, integer=False):
    if not value:
        return None
    if not re.fullmatch(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:[.][0-9]+)?", value):
        raise ValueError("结算单金额或手数格式错误")
    n = float(value.replace(",", ""))
    if not math.isfinite(n) or abs(n) > 1e15 or integer and (n < 0 or not n.is_integer()):
        raise ValueError("结算单数值超出范围")
    return int(n) if integer else n


def parse(raw, day, profile):
    from tqsdk.lib import parse_settlement_info

    from ..tianqin import audit_identity

    encoding, text = decode(raw)
    try:
        data = parse_settlement_info(text)
    except Exception:
        raise ValueError('无法解析，请使用官方格式的单日人民币结算单') from None
    account = data["account"]
    account_id = account["account_id"]
    if len(re.findall(r"AccountID\s*[:：]", text, re.I)) != 1 or account["currency"] not in (
        "CNY",
        "RMB",
        "人民币",
    ):
        raise ValueError("只支持单份人民币结算单")
    if date.fromisoformat(data["trading_day"].replace("/", "-")).isoformat() != day:
        raise ValueError("结算单交易日不符")
    if (
        audit_identity('live', {}, dict(broker_id=profile['broker_id'], account_id=account_id))
        != profile['identity']
    ):
        raise ValueError("结算单资金账户不符")
    trades = []
    positions = []
    for row in data["trades"] + data["positions"]:
        if row['account_id'] != account_id or not re.fullmatch(
            '[a-zA-Z]{1,4}[0-9]{3,4}', row['instrument_id']
        ):
            raise ValueError("明细账户或期货合约不符")
        instrument = row["instrument_id"]
        if 'trade_id' in row:
            if not re.fullmatch(r"[0-9A-Za-z._-]{0,64}", row["trade_id"]):
                raise ValueError("成交编号格式不支持")
            trades.append(
                dict(
                    instrument_id=instrument,
                    exchange_trade_id=row["trade_id"],
                    direction={"买": "BUY", "卖": "SELL", "BUY": "BUY", "SELL": "SELL"}.get(row["direction"]),
                    offset={
                        "开": "OPEN",
                        "开仓": "OPEN",
                        "平": "CLOSE",
                        "平仓": "CLOSE",
                        "平今": "CLOSETODAY",
                        "平昨": "CLOSE",
                    }.get(row["offset"]),
                    volume=number(row["volume"], True),
                    price=number(row["price"]),
                    commission=number(row["commission"]),
                )
            )
        else:
            positions.append(
                dict(
                    instrument_id=instrument,
                    pos_long=number(row['long_position'], True),
                    pos_short=number(row['short_position'], True),
                )
            )
    return dict(
        sha256=hashlib.sha256(raw).hexdigest(),
        encoding=encoding,
        funds=dict(
            balance=number(account["balance_cf"]),
            pre_balance=number(account["balance_bf"]),
            commission=number(account["commission"]),
            available=number(account["fund_available"]),
        ),
        trades=trades if "成交记录 Transaction Record" in text else None,
        positions=positions if "持仓汇总 Positions" in text else None,
    )
