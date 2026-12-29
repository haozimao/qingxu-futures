# 离线恢复：验证备份、保存当前副本、清理登录及连接状态，不恢复交易运行。
"""Offline restore of a user-selected trusted backup. Never extracts archive paths."""

import argparse
import hashlib
import json
import re
import shutil
import sqlite3
import sys
import time
import zipfile
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.paths import DATA, PLUGINS
from scripts.system import owned


# 执行本文件的离线恢复：验证备份、保存当前副本、清理登录及连接状态，不恢复交易运行。
def main():
    parser = argparse.ArgumentParser(description='停止平台后恢复可信的青序备份；会替换平台密码和研究记录')
    parser.add_argument('archive', type=Path)
    parser.add_argument('--confirm', action='store_true', help='确认覆盖当前数据；旧数据会先保存副本')
    args = parser.parse_args()
    if owned():
        raise SystemExit('请先运行停止系统脚本。')
    if not args.confirm:
        raise SystemExit('恢复会替换当前记录和平台密码。确认后添加 --confirm；不要恢复来源不明的策略代码。')
    current = DATA / 'platform.sqlite3'
    if current.exists():
        with closing(sqlite3.connect(current)) as db:
            if db.execute(
                "SELECT 1 FROM tasks WHERE status IN ('queued','starting','running','stopping') LIMIT 1"
            ).fetchone():
                raise SystemExit("当前库仍有活动任务记录，请先完成任务和仓单核对")
    with zipfile.ZipFile(args.archive) as z:
        manifest = json.loads(z.read('manifest.json'))
        if manifest.get('format') != 'qingxu-v1' or any(i.file_size > 100_000_000 for i in z.infolist()):
            raise SystemExit('不支持的备份格式或文件过大')
        files = z.namelist()
        if len(set(files)) != len(files):
            raise SystemExit("备份存在重名文件，未恢复")
        if "sha256" in manifest or str(manifest.get("version", "0")).split(".")[0] != "0":
            expected = manifest.get("sha256")
            if not isinstance(expected, dict) or set(expected) != set(files) - {"manifest.json"}:
                raise SystemExit("备份清单不完整，未恢复")
            for name, digest in expected.items():
                with z.open(name) as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                        raise SystemExit("备份文件摘要不一致，未恢复")
        temp = DATA / 'restore.sqlite3'

        temp.write_bytes(z.read('platform.sqlite3'))
        with closing(sqlite3.connect(temp)) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if (
                not {'meta', 'tasks', 'strategies', 'events', 'sessions'} <= tables
                or db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok'
            ):
                raise SystemExit('备份数据库无效，当前数据未修改')
            db.execute('DELETE FROM sessions')
            db.execute(
                "UPDATE tasks SET status='interrupted',error='从备份恢复，未自动重启交易任务' WHERE status IN ('queued','starting','running','stopping')"
            )
            db.execute(
                "DELETE FROM meta WHERE key IN ('broker','broker_stop','last_account','broker_last_account','live_broker','live_broker_stop','live_broker_last_account','live_profile')"
            )
            db.commit()
        audit_temp = None
        if 'audit.sqlite3' in z.namelist() and not (DATA / 'audit.sqlite3').exists():
            # 审计副本必须在覆盖研究数据库前验证，避免错误备份导致部分恢复。
            audit_temp = DATA / 'restore-audit.sqlite3'
            audit_temp.write_bytes(z.read('audit.sqlite3'))
            with closing(sqlite3.connect(audit_temp)) as db:
                if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise SystemExit('审计备份损坏，当前研究数据未修改')
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {'audit', 'risk_days'} <= tables:
                    raise SystemExit('审计备份格式不正确，当前研究数据未修改')
        before = DATA / 'backups' / ('before-restore-' + time.strftime('%Y%m%d-%H%M%S'))
        before.mkdir(parents=True)
        with (
            closing(sqlite3.connect(DATA / 'platform.sqlite3')) as src,
            closing(sqlite3.connect(before / 'platform.sqlite3')) as dst,
        ):
            src.backup(dst)
        shutil.copytree(PLUGINS, before / 'strategies')
        with (
            closing(sqlite3.connect(temp)) as src,
            closing(sqlite3.connect(DATA / 'platform.sqlite3')) as dst,
        ):
            src.backup(dst)
        for name in z.namelist():
            if re.fullmatch(r'strategies/[a-z][a-z0-9_]*\.py', name):
                (PLUGINS / Path(name).name).write_bytes(z.read(name))
        # 研究恢复不能覆盖已有实盘审计；仅全新机器无账本时恢复备份副本。
        if audit_temp:
            audit_temp.replace(DATA / 'audit.sqlite3')
        temp.unlink()
    print('已恢复研究记录及策略模板。快期凭据保留本机配置；启动后先核对账户。')


if __name__ == '__main__':
    main()
