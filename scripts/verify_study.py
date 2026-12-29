"""在本机重算实验室导出，不导入用户脚本，不查询柜台或任务库。"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.studies.attribution import digest
from app.studies.reports import Study, replay


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    args = parser.parse_args()
    data = json.loads(args.archive.read_text(encoding='utf-8-sig'))
    saved = data['report']
    result = replay(
        data['tasks'],
        Study(**saved['settings']).model_dump(),
        data['days'],
        version=saved['version'],
        legacy='analysis_version' not in saved,
    )
    if digest(result) != digest(saved):
        raise SystemExit('输入、计算结果或分析版本发生变化，请核对原始记录')
    print('研究结果复核一致', result['sha256'])


if __name__ == "__main__":
    main()
