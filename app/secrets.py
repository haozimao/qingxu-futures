# 凭据存储：使用 Windows 当前用户 DPAPI 加密，模拟认证与实盘凭据分别保存。
"""Windows user-bound encrypted authentication material."""

import ctypes
import json
import uuid
from ctypes import wintypes

from .paths import LOCAL

FILE = LOCAL / 'credentials.dpapi'
LIVE_FILE = LOCAL / 'live-credentials.dpapi'


class Blob(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]


# 调用系统加解密 API，并释放系统分配的内存。
def transform(data, decrypt=False):
    buf = ctypes.create_string_buffer(data)
    src = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    dst = Blob()
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    if decrypt:
        ok = crypt.CryptUnprotectData(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst))
    else:
        ok = crypt.CryptProtectData(
            ctypes.byref(src), 'Personal quant platform', None, None, None, 1, ctypes.byref(dst)
        )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(dst.data, dst.size)
    finally:
        kernel.LocalFree(dst.data)


# 读取并解密本机保存的凭据；不输出解密后的内容。
def load():
    if not FILE.exists():
        raise RuntimeError('请先在系统设置中配置快期账户')
    return json.loads(transform(FILE.read_bytes(), True))


# 原子替换已加密的配置文件，避免写到一半留下损坏数据。
def save(username, password):
    temp = FILE.with_suffix('.tmp')
    temp.write_bytes(transform(json.dumps({'username': username, 'password': password}).encode()))
    temp.replace(FILE)


# 仅读取独立的实盘凭据文件，缺失时报告配置错误。
def load_live():
    if not LIVE_FILE.exists():
        raise RuntimeError('请先配置实盘账户')
    return json.loads(transform(LIVE_FILE.read_bytes(), True))


# 单独加密保存期货公司、资金账号及交易密码。
def save_live(broker_id, account_id, password):
    key = uuid.uuid4().hex
    temp = LIVE_FILE.with_suffix('.tmp')
    temp.write_bytes(
        transform(
            json.dumps(
                {'version': key, 'broker_id': broker_id, 'account_id': account_id, 'password': password}
            ).encode()
        )
    )
    temp.replace(LIVE_FILE)
    return key
