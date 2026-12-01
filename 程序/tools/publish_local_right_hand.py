"""把用户实际导出的本机右手 PDF 放入查谱首页的固定位置。"""
from pathlib import Path
from contextlib import contextmanager
import hashlib
import json
import os
import re
import shutil
import time
import uuid


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


@contextmanager
def catalogue_lock(folder):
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


def publish_pdf(root, song, pdf):
    returned = root / '成品乐谱/服务器回传'
    label = re.sub(r'[^\w .（）()-]', '_', song).strip(' .')[:80] or '乐谱'
    relative = '乐谱/' + label + '/吉他伴奏谱.pdf'
    destination = returned / relative
    with catalogue_lock(returned):
        snapshot = json.loads((returned / '全部乐谱.download.json').read_bytes())
        entry = next((item for item in snapshot['files'] if item['path'] == relative), None)
        if entry is None:
            return
        target_hash = digest(pdf)
        same = destination.is_file() and digest(destination) == target_hash
        marker = destination.with_suffix('.本机选法.json')
        record = dict(server=entry['sha256'], local=target_hash)
        if same and marker.exists() and json.loads(marker.read_bytes()) == record:
            return
        suffix = '.' + uuid.uuid4().hex + '.next'
        stage = destination.with_name(destination.name + suffix)
        side = marker.with_name(marker.name + suffix)
        before = marker.read_bytes() if marker.exists() else None
        try:
            if not same:
                shutil.copyfile(pdf, stage)
                if digest(stage) != target_hash:
                    raise OSError('本机生成的 PDF 复制不完整')
            side.write_text(json.dumps(record), encoding='utf-8')
            side.replace(marker)
            try:
                if not same:
                    stage.replace(destination)
            except BaseException:
                if before is None:
                    marker.unlink(missing_ok=True)
                else:
                    side.write_bytes(before)
                    side.replace(marker)
                raise
        finally:
            stage.unlink(missing_ok=True)
            side.unlink(missing_ok=True)


def publish_if_current(job, folder, program):
    if os.name != 'nt' or folder.parent.name != 'local':
        return
    from guitar_pattern_configurations import editor_workspace
    from current_right_hand_score import catalogue_name, song_version
    project = Path(job['source'])
    if project.parent.parent != editor_workspace(program).resolve() / 'saved':
        return
    if not project.is_file() or digest(project) != job['source_hashes'].get(str(project)):
        raise ValueError('导出期间本机右手配置已改变，请从新配置重新导出')
    saved = json.loads(project.read_bytes())
    source = saved.get('right_hand_selection_source', {}).get('project')
    label = catalogue_name(source, job['title'], program.parent)
    if project.parent.name != song_version(label):
        raise ValueError('右手谱与曲库登记名不一致')
    if not (program.parent / '成品乐谱/服务器回传/全部乐谱.download.json').is_file():
        return
    publish_pdf(program.parent, label, folder / 'files' / job['outputs']['pdf'])
