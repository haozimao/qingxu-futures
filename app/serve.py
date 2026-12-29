# 服务启动入口：生成本机停机令牌，再启动同源 Web 服务。
import os
import secrets

import uvicorn

from . import observability as obs
from . import server
from .paths import LOCAL


# 执行本文件的服务启动入口：生成本机停机令牌，再启动同源 Web 服务。
def main():
    obs.install_hooks()
    (LOCAL / 'control.token').write_text(secrets.token_urlsafe(40), encoding='utf-8')
    config = uvicorn.Config(
        server.app,
        host='0.0.0.0' if os.environ.get('QUANT_LAN_READONLY') == '1' else '127.0.0.1',
        port=int(os.environ.get('QUANT_PORT', '8765')),
        access_log=False,
        timeout_graceful_shutdown=50,
    )
    instance = uvicorn.Server(config)
    server.shutdown_callback = lambda: setattr(instance, 'should_exit', True)
    instance.run()


if __name__ == '__main__':
    main()
