"""主动告警在独立线程发送，网络慢或失效不得阻塞账户事件循环。"""

import json
import threading
import time
from urllib.parse import urlparse

import httpx

from . import observability as obs
from .paths import LOCAL
from .secrets import transform

FILE = LOCAL / 'alerts.dpapi'


def load():
    if not FILE.exists():
        return {'enabled': False, 'url': ''}
    return json.loads(transform(FILE.read_bytes(), True))


def save(enabled, url):
    """密钥往往在 webhook 地址中，地址整体加密且不回显。"""
    parsed = urlparse(url)
    if enabled and (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password):
        raise ValueError('启用时请填写有效的 HTTPS webhook 地址')
    temp = FILE.with_suffix('.tmp')
    temp.write_bytes(transform(json.dumps({'enabled': enabled, 'url': url}).encode()))
    temp.replace(FILE)


def settings():
    try:
        config = load()
        return {'enabled': bool(config.get('enabled')), 'configured': bool(config.get('url'))}
    except Exception:
        return {'enabled': False, 'configured': False, 'error': '告警配置无法解密，请在本机重新设置'}


class Notifier:
    def __init__(self):
        self.started = time.time()
        self.seen = set()
        self.closed = False
        self.last_delivery = None
        self.thread = threading.Thread(target=self.run, name='alert-notifier', daemon=True)
        self.thread.start()

    def run(self):
        while not self.closed:
            try:
                config = load()
                if config.get('enabled'):
                    for item in reversed(obs.read_logs(limit=300)):
                        if (
                            item['time'] < self.started
                            or item['level'] not in ('ERROR', 'CRITICAL')
                            or item['id'] in self.seen
                            or item['code'] == 'ALERT_DELIVERY_FAILED'
                        ):
                            continue
                        text = (
                            '青序告警：'
                            + item['code']
                            + '\n'
                            + item['message']
                            + '\n任务：'
                            + item.get('task_id', '—')
                            + '\n请登录平台系统诊断查看。'
                        )
                        try:
                            # 兼容企业微信机器人文本消息；默认禁用，需用户在本机配置后才发送。
                            with httpx.Client(timeout=2, trust_env=False, follow_redirects=False) as client:
                                response = client.post(
                                    config['url'], json={'msgtype': 'text', 'text': {'content': text}}
                                )
                                response.raise_for_status()
                                result = response.json()
                                if result.get('errcode', 0) != 0:
                                    raise RuntimeError('remote_rejected')
                            self.last_delivery = time.time()
                            self.seen.add(item['id'])
                        except Exception:
                            obs.emit(
                                'WARNING',
                                'ALERT_DELIVERY_FAILED',
                                '外部告警发送失败；本机日志仍保留，稍后重试',
                            )
                            break
                    if len(self.seen) > 10000:
                        self.seen = set(list(self.seen)[-5000:])
            except Exception:
                pass  # 告警配置故障不能杀死交易进程；设置接口单独展示配置读取状态。
            time.sleep(3)

    def close(self):
        self.closed = True
        self.thread.join(0.2)
