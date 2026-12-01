"""回收已经由调用方核对归属和内容的自动产物。"""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import uuid


def recycle(path):
    path = Path(path)
    if path != path.resolve(strict=True) or path.parent == path:
        raise ValueError('回收位置不是普通的本地文件或文件夹。')
    if os.name != 'nt':
        import subprocess
        result = subprocess.run(['gio', 'trash', '--', str(path)], capture_output=True, text=True)
        if result.returncode:
            raise OSError(result.stderr.strip() or '回收失败：' + str(path))
        if path.exists():
            raise OSError('回收站没有接收文件：'+str(path))
        return
    ole = ctypes.OleDLL('ole32')
    shell = ctypes.OleDLL('shell32')
    pointer = ctypes.c_void_p
    def guid(value):
        return (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(value).bytes_le)

    def call(obj, index, types, *args):
        methods = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(pointer))).contents
        result = ctypes.WINFUNCTYPE(ctypes.c_long, pointer, *types)(methods[index])(obj, *args)
        if result < 0:
            raise OSError(f'Windows 回收失败（0x{result & 0xffffffff:08x}）')

    # IFileOperation with FOFX_RECYCLEONDELETE. Do not fall back to an unlink.
    ole.CoInitialize(None)
    operation, item = pointer(), pointer()
    try:
        ole.CoCreateInstance(guid('3ad05575-8857-4850-9277-11b85bdb8e09'), None, 1,
                             guid('947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8'), ctypes.byref(operation))
        shell.SHCreateItemFromParsingName(wintypes.LPCWSTR(str(path)), None,
                                         guid('43826d1e-e718-42ee-bc55-a1e261c37bfe'), ctypes.byref(item))
        call(operation, 5, [wintypes.DWORD], 0x20080054 | 0x400)
        call(operation, 18, [pointer, pointer], item, None)
        call(operation, 21, [])
        aborted = wintypes.BOOL()
        call(operation, 22, [ctypes.POINTER(wintypes.BOOL)], ctypes.byref(aborted))
        if aborted.value or path.exists():
            raise OSError('Windows 没有完成回收，文件留待下次核对。')
    finally:
        for obj in (item, operation):
            if obj:
                methods = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(pointer))).contents
                ctypes.WINFUNCTYPE(wintypes.ULONG, pointer)(methods[2])(obj)
        ole.CoUninitialize()
