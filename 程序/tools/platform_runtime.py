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



def yourmt3_paths():
    home = Path.home()
    checkpoint = (home / '.mt3_checkpoints/yourmt3' /
                  'mc13_256_g4_all_v7_mt3f_sqr_rms_moe_wf4_n8k2_silu_rope_rp_b36_nops/last.ckpt')
    defaults = (('PYTHON', home / '.conda/envs/yourmt3' / ('python.exe' if os.name == 'nt' else 'bin/python')),
                ('CHECKPOINT', checkpoint), ('CACHE_DIR', PROGRAM / '.cache/polyphonic_v3'))
    return tuple(Path(os.environ.get('SMG_YOURMT3_' + key) or default).expanduser().absolute()
                 for key, default in defaults)
