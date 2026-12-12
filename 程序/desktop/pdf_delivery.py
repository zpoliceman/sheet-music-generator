"""在同一把锁下提交服务器的七件成品、下载清单与查阅页。"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from returned_catalogue import (PDF_ROLES, ROLE_SUFFIXES, SNAPSHOT, delivery_filename,
                                delivery_label, file_digest, render_snapshot)


@contextmanager
def delivery_lock(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / '.lock').open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt
            if handle.tell() == 0:
                handle.write(b'0')
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def replace_files(stage, replacements):
    """同一文件系统内替换文件，调用方持锁。发生异常时按提交的反序恢复。"""
    applied = []
    try:
        for index, (source, target) in enumerate(replacements):
            backup = None
            if source is None:
                backup = stage / f'{index}.removed'
                os.replace(target, backup)
            else:
                if target.is_file():
                    backup = stage / f'{index}.backup'
                    try:
                        os.link(target, backup)
                    except OSError:
                        shutil.copy2(target, backup)
                os.replace(source, target)
            applied.append((target, backup))
    except BaseException:
        for target, backup in reversed(applied):
            if backup is None:
                target.unlink()
            else:
                os.replace(backup, target)
        raise


def publish(workspace, song, target, files, *, page_counts=None):
    """files 按清单角色提供已校验的七个导出文件。"""
    workspace = Path(workspace).resolve()
    target = Path(target).resolve(strict=True)
    if files.keys() != ROLE_SUFFIXES.keys():
        raise ValueError('正式回传需要七种成品角色各一件')
    paths = {role: Path(path).resolve(strict=True) for role, path in files.items()}
    pages = {Path(path).resolve(): count for path, count in (page_counts or {}).items()}
    if len(set(paths.values())) != len(ROLE_SUFFIXES):
        raise ValueError('不同角色指向同一个成品文件')
    for role, path in paths.items():
        if not path.is_file() or not path.is_relative_to(target) or path.suffix.lower() != Path(ROLE_SUFFIXES[role]).suffix:
            raise ValueError(f'回传成品路径或类型无效：{path}')
        if role in PDF_ROLES:
            with path.open('rb') as handle:
                if handle.read(5) != b'%PDF-':
                    raise ValueError(f'无法识别成品 PDF：{path}')

    root = workspace / '主机回传'
    library = root / '乐谱'
    label = delivery_label(song)
    with delivery_lock(root):
        library.mkdir(exist_ok=True)
        dest = library / label
        with TemporaryDirectory(prefix='.提交-', dir=root) as temporary:
            stage = Path(temporary)
            replacements = []
            roles = {}
            reported = {}
            for role, source in paths.items():
                filename = delivery_filename(label, role)
                destination = dest / filename
                checksum = file_digest(source)
                if destination.is_file() and file_digest(destination) == checksum:
                    staged_path = destination
                else:
                    staged_path = stage / filename
                    shutil.copyfile(source, staged_path)
                    if file_digest(staged_path) != checksum:
                        raise IOError('回传暂存文件校验失败：' + filename)
                    replacements.append((staged_path, destination))
                roles[role] = staged_path
                if source in pages:
                    reported[staged_path] = pages[source]

            snapshot = render_snapshot(workspace, label, reported, staged=roles)
            history = stage / '查阅.html'
            manifest = stage / SNAPSHOT
            history.write_bytes(snapshot['history_html'].encode('utf-8'))
            manifest.write_text(json.dumps(snapshot, ensure_ascii=False), 'utf-8')
            obsolete = [dest / name for name in ('吉他伴奏谱.pdf', '吉他弹唱谱.pdf',
                        f'{label}_吉他伴奏谱.pdf', '人声简谱.pdf') if (dest / name).is_file()]
            replacements.extend((None, old) for old in obsolete)
            # SFTP clients reopen the manifest when a download disagrees. Expose it last.
            replacements.extend(((history, root / history.name), (manifest, root / manifest.name)))
            dest.mkdir(exist_ok=True)
            try:
                replace_files(stage, replacements)
            except BaseException:
                if not any(dest.iterdir()):
                    dest.rmdir()
                raise
    return snapshot
