"""将同一次实印的右手吉他三件套安装到固定位置。"""
from pathlib import Path
from contextlib import contextmanager
import hashlib
import json
import os
import re
import shutil
import tempfile
import time

GUITAR_SUFFIXES = {
    'guitar_pdf': '吉他弹唱谱.pdf',
    'guitar_midi': '吉他弹唱谱.mid',
    'guitar_audio': '吉他弹唱谱.mp3',
}


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


@contextmanager
def catalogue_lock(folder):
    if os.name != 'nt':
        import fcntl
        with (folder / '.接收.lock').open('a+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield
        return
    import msvcrt
    for attempt in range(60):
        try:
            lock = (folder / '.接收.lock').open('a+b')
        except PermissionError:
            if attempt == 59:
                raise
            time.sleep(.2)
            continue
        try:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            break
        except OSError:
            lock.close()
            if attempt == 59:
                raise
            time.sleep(.2)
    try:
        yield
    finally:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        lock.close()


def catalogue_entry(snapshot, label):
    from printed_guitar_baseline import guitar_pdf_names
    files = {item['path']: item for item in snapshot['files']}
    for name in guitar_pdf_names(label):
        entry = files.get(f'乐谱/{label}/{name}')
        if entry is not None:
            return entry
    return None


def replace_files(files):
    """先备份和核验所有目标，再替换。调用方持有目录的接收锁。"""
    folder = next(iter(files)).parent
    with tempfile.TemporaryDirectory(prefix='.选法-', dir=folder) as temporary:
        work = Path(temporary)
        staged, backups, installed = {}, {}, []
        for index, (target, source) in enumerate(files.items()):
            stage = work / f'{index}.next'
            if isinstance(source, bytes):
                stage.write_bytes(source)
            else:
                shutil.copyfile(source, stage)
                if digest(stage) != digest(source):
                    raise OSError(f'复制不完整：{source.name}')
            staged[target] = stage
            if target.exists():
                backup = work / f'{index}.old'
                shutil.copyfile(target, backup)
                backups[target] = backup
        try:
            for target, stage in staged.items():
                stage.replace(target)
                installed.append(target)
        except BaseException:
            for target in reversed(installed):
                if target in backups:
                    backups[target].replace(target)
                else:
                    target.unlink()
            raise


def publish_pdf(root, song, pdf, media, *, expected_server_pdf=None):
    returned = root / '成品乐谱/服务器回传'
    label = re.sub(r'[^\w .（）()-]', '_', song).strip(' .')[:80] or '乐谱'
    with catalogue_lock(returned):
        snapshot = json.loads((returned / '全部乐谱.download.json').read_bytes())
        entry = catalogue_entry(snapshot, label)
        if entry is None:
            raise ValueError('查谱首页缺少这首歌的固定路径：' + song)
        if expected_server_pdf and entry['sha256'] != expected_server_pdf:
            raise ValueError('服务器吉他谱已换版，请按新版重新选择右手弹法')
        folder = returned / '乐谱' / label
        destination = returned / entry['path']
        sources = {'guitar_pdf': pdf, **media}
        if sources.keys() != GUITAR_SUFFIXES.keys():
            raise ValueError('本机右手选法需要同一份工程生成 PDF、MIDI 和 MP3')
        local = {role: digest(path) for role, path in sources.items()}
        targets = {role: folder / f'{label}_{suffix}' for role, suffix in GUITAR_SUFFIXES.items()}
        targets['guitar_pdf'] = destination
        if snapshot.get('version') == 2:
            entries = {item['role']: item for item in snapshot['files']
                       if item['song'] == label and item['role'] in GUITAR_SUFFIXES}
            if entries.keys() != sources.keys():
                raise ValueError('已安装的清单缺少服务器吉他三件套')
            for role, item in entries.items():
                if returned / item['path'] != targets[role]:
                    raise ValueError('服务器吉他三件套路径与固定位置不符')
            record = dict(version=2, server_sha256={r: i['sha256'] for r, i in entries.items()},
                          local_sha256=local)
        else:
            record = dict(server=entry['sha256'], local=local['guitar_pdf'])
        marker = destination.with_suffix('.本机选法.json')
        files = {targets[role]: path for role, path in sources.items()}
        files[marker] = json.dumps(record, ensure_ascii=False).encode('utf8')
        replace_files(files)
    return targets


def publish_if_current(job, folder, program, label, media, *, expected_server_pdf=None):
    project = Path(job['source'])
    if not project.is_file() or digest(project) != job['source_hashes'].get(str(project)):
        raise ValueError('导出期间本机右手配置已改变，请从新配置重新导出')
    pdf = folder / 'files' / job['outputs']['pdf']
    if digest(pdf) != job['output_hashes'][pdf.name]:
        raise ValueError('导出的右手 PDF 摘要不符，请重新保存')
    return publish_pdf(program.parent, label, pdf, media, expected_server_pdf=expected_server_pdf)
