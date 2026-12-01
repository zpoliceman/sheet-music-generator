"""两个网页共用的默认吉他弹唱排版与隔离导出。"""
from pathlib import Path
import sys

tools_dir = str(Path(__file__).resolve().parents[2] / "tools")
if tools_dir not in sys.path:
    sys.path.insert(0, tools_dir)
