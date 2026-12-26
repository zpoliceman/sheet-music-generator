"""制谱任务使用的解释器、进程组和中文字体。"""
from contextlib import contextmanager, suppress
from functools import lru_cache
from pathlib import Path
import os
import signal
import subprocess
import threading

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


def roformer_paths():
    home = Path.home()
    defaults = (('PYTHON', home / '.conda/envs/roformer' / ('python.exe' if os.name == 'nt' else 'bin/python')),
                ('MODEL_DIR', home / '.roformer_checkpoints'))
    return tuple(Path(os.environ.get('SMG_ROFORMER_' + key) or default).expanduser().absolute()
                 for key, default in defaults)


def process_group_options():
    """Isolate a task command from the signal group of its caller."""
    if os.name == 'nt':
        return {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    return {'start_new_session': True}


@contextmanager
def termination_requested():
    """Defer SIGTERM to the polling loop so it can reap a newly launched child."""
    requested = False

    def mark_requested(_signum, _frame):
        nonlocal requested
        requested = True

    if threading.current_thread() is not threading.main_thread():
        yield lambda: False
        return
    previous = signal.signal(signal.SIGTERM, mark_requested)
    try:
        yield lambda: requested
    finally:
        signal.signal(signal.SIGTERM, previous)


def terminate_process_tree(child, *, grace_seconds=2):
    if os.name == 'nt':
        if child.poll() is None:
            try:
                subprocess.run(['taskkill', '/PID', str(child.pid), '/T', '/F'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=subprocess.CREATE_NO_WINDOW, timeout=grace_seconds)
            except (OSError, subprocess.TimeoutExpired):
                pass
            if child.poll() is None:
                child.kill()
    else:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGTERM)
        try:
            child.wait(timeout=grace_seconds)
        except subprocess.TimeoutExpired:
            pass
        finally:
            # The group may still have descendants after its leader exits.
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
    child.wait()
