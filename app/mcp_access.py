"""本机 MCP 自动识别同一 Windows 用户，服务每次启动换钥，无需网页会话或续期。"""

import hashlib
import secrets

from .secrets import transform

FILENAME = 'mcp-local.dpapi'


def initialize(directory):
    """只保存加密的随机密钥，写入失败时关闭本次 MCP 入口，不阻断平台启动。"""
    key = secrets.token_hex(32).encode('ascii')
    try:
        (directory / FILENAME).write_bytes(transform(key))
    except OSError:
        return b''
    return hashlib.sha256(key).digest()
