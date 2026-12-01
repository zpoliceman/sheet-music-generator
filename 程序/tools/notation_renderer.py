"""Windows 字体库按实际安装路径读取乐谱字体。"""
from pathlib import Path
import verovio

verovio.setDefaultResourcePath(str((Path(verovio.__file__).parent / 'data').resolve()))
