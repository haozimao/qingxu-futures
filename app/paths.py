# 统一项目路径：研究数据、运行结果、私有配置与策略目录各自独立。
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(os.environ.get('QUANT_DATA_DIR', ROOT / 'data')).resolve()
DATA.mkdir(parents=True, exist_ok=True)
RUNS = DATA / 'runs'
RUNS.mkdir(exist_ok=True)
LOCAL = Path(os.environ.get('QUANT_LOCAL_DIR', ROOT / '.local')).resolve()
LOCAL.mkdir(exist_ok=True)
PLUGINS = ROOT / 'strategies'
