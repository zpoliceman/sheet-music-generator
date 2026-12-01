"""Windows 字体库按实际安装路径读取乐谱字体。"""
import os
from pathlib import Path
import verovio

resources = (Path(verovio.__file__).parent / 'data').resolve()
resource_path = str(resources)
if os.name == 'nt' and not resource_path.isascii():
    # The desktop worker runs in 程序. The native loader accepts an ASCII relative
    # path even when the Windows working directory has a non-ASCII name.
    try:
        relative = os.path.relpath(resources)
    except ValueError:  # The caller is on another drive.
        relative = None
    if relative and relative.isascii():
        resource_path = relative
verovio.setDefaultResourcePath(resource_path)
