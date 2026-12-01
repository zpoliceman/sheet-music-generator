"""制谱任务在 Windows 和 Linux 上使用的解释器、浏览器及中文字体。"""
from functools import lru_cache
from pathlib import Path
import os
import subprocess

PROGRAM = Path(__file__).resolve().parents[1]
BIN = Path('Scripts/python.exe') if os.name == 'nt' else Path('bin/python')
MODEL_PYTHON = PROGRAM / '.venv-gpu' / BIN
PRINT_PYTHON = PROGRAM / 'HTML/.venv' / BIN
if os.name == 'nt' and not PRINT_PYTHON.is_file():
    PRINT_PYTHON = MODEL_PYTHON
CHROME = 'C:/Program Files/Google/Chrome/Application/chrome.exe' if os.name == 'nt' else None


@lru_cache(maxsize=2)
def font_path(bold=False):
    if os.name == 'nt':
        return Path('C:/Windows/Fonts') / ('msyhbd.ttc' if bold else 'msyh.ttc')
    pattern = 'Noto Sans CJK SC:style=' + ('Bold' if bold else 'Regular')
    path = subprocess.check_output(['fc-match', '-f', '%{file}', pattern], text=True).strip()
    if not path or not Path(path).is_file():
        raise FileNotFoundError('找不到中文谱面字体 ' + pattern)
    return Path(path)

