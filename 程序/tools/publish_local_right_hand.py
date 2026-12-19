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
            if source is None:
                stage = None
            elif isinstance(source, bytes):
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
                if stage is None:
                    target.unlink()
                else:
                    stage.replace(target)
                installed.append(target)
        except BaseException:
            for target in reversed(installed):
                if target in backups:
                    backups[target].replace(target)
                else:
                    target.unlink()
            raise


def _read_part(returned,ref):
    path=returned/ref['data']
    if path.resolve()!=path.absolute() or digest(path)!=ref['sha256']:
        raise ValueError('已安装分谱摘要或路径异常')
    return json.loads(path.read_bytes())


def recording_policy(folder):
    snapshot=json.loads((folder.parents[1]/'全部乐谱.download.json').read_bytes())
    row=next((r for r in snapshot.get('follow',{}).get('songs',[]) if r['song']==folder.name),None)
    if not row:
        return {}
    import sys
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'desktop'))
    from returned_catalogue import validate_snapshot
    validate_snapshot(snapshot)
    clock=_read_part(folder.parents[1],row['parts']['vocal'])['clock']
    return {'full_recording':clock['full_recording']}


def _local_follow(returned,snapshot,row,job,sources,record,marker,work,files):
    from types import SimpleNamespace
    from score_follow_build import recompose
    from score_follow_clock import audit
    from score_follow_schema import assemble
    from score_follow_render import render
    from score_follow_verify import compare,verify
    from right_hand_delivery import verify_performance
    if not job or job['outputs'].get('follow')!='follow_guitar.json':
        raise ValueError('本次实印没有跟谱坐标，请重新打印')
    pdf=sources['guitar_pdf']
    raw=pdf.parent/job['outputs']['follow']
    if (digest(raw)!=job['output_hashes'].get(raw.name) or
            digest(pdf)!=job['output_hashes'].get(pdf.name)):
        raise ValueError('实印跟谱坐标或 PDF 摘要不符')
    project_path=Path(job['performance_project'])
    verify_performance(job,project_path)
    project=json.loads(project_path.read_bytes())
    plan=json.loads((project_path.parent/'guitar/repeat_plan.json').read_bytes())
    bars=plan['actual_measure_timeline']
    parts={k:_read_part(returned,row['parts'][k]) for k in ('piano','vocal')}
    paths={f['role']:returned/f['path'] for f in snapshot['files'] if f['song']==row['song']}
    for item in snapshot['files']:
        if item['song']==row['song'] and item['role'] not in sources and digest(paths[item['role']])!=item['sha256']:
            raise ValueError('服务器成品摘要不符 '+item['path'])
    paths.update(sources)
    clock,timing=audit(project,bars,paths,parts['vocal']['clock']['full_recording'])
    pages=render(pdf,work,job['pages'])
    local_pdf=record['local_sha256']['guitar_pdf']
    source=SimpleNamespace(song_id=row['id'],bars=bars,clock=clock,timing=timing,paths=paths,
                           files={'guitar_pdf':dict(sha256=local_pdf,pages=len(pages))})
    rows=json.loads(raw.read_bytes())
    checks=compare(pdf,pdf,'guitar',rows)
    data=parts['guitar']=assemble(source,'guitar',pages,rows)
    verify(source,data,work,checks,exact=True)
    prior=json.loads(marker.read_bytes()).get('follow') if marker.exists() else None
    entry=returned/row['entry']
    expected=prior['entry_sha256'] if prior else row['entry_sha256']
    if digest(entry)!=expected:
        raise ValueError('已安装试听入口摘要不符')
    html=recompose(entry,parts,record['local_sha256'])
    import hashlib
    payload=json.dumps(data,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()
    name=row['parts']['guitar']['data']
    directory=Path(name).parent
    images=[]
    for p in pages:
        rel=directory/p['image']
        images.append(dict(path=rel.as_posix(),sha256=p['sha256']))
        files[returned/rel]=work/p['image']
    files[returned/name]=payload
    files[entry]=html
    old=prior['guitar'] if prior else row['parts']['guitar']
    for item in old['images']:
        path=returned/item['path']
        if (path.parent!=returned/directory or not re.fullmatch(r'p[0-9]{3,}-[a-f0-9]{8}\.webp',path.name)):
            raise ValueError('本机谱图路径异常')
        if path not in files and path.exists():
            files[path]=None
    for path in files:
        if path.resolve()!=path.absolute() or not path.resolve().is_relative_to(returned.resolve()):
            raise ValueError('本机目标路径异常')
    record['follow']=dict(id=row['id'],entry_sha256=hashlib.sha256(html).hexdigest(),
                          guitar=dict(data=name,sha256=hashlib.sha256(payload).hexdigest(),
                                      images=images,pdf_sha256=local_pdf))


def publish_pdf(root, song, pdf, media, *, expected_server_pdf=None,job=None):
    returned = root / '成品乐谱/服务器回传'
    label = re.sub(r'[^\w .（）()-]', '_', song).strip(' .')[:80] or '乐谱'
    with catalogue_lock(returned):
        snapshot = json.loads((returned / '全部乐谱.download.json').read_bytes())
        if job and 'mastering_vocals_sha256' in job:
            expected = job['mastering_vocals_sha256']
            tracks = [f for f in snapshot['files'] if f['song'] == label and f['role'] == 'vocals_audio']
            if ([f['sha256'] for f in tracks] != ([expected] if expected else [])
                    or (tracks and digest(returned/tracks[0]['path']) != expected)):
                raise ValueError('限幅所用的单人声已换版，请重新保存')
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
        if snapshot.get('version') == 3:
            import sys
            desktop = str(Path(__file__).resolve().parents[1]/'desktop')
            if desktop not in sys.path:
                sys.path.insert(0, desktop)
            from returned_catalogue import validate_snapshot
            validate_snapshot(snapshot)
        if snapshot.get('version') in (2, 3):
            entries = {item['role']: item for item in snapshot['files']
                       if item['song'] == label and item['role'] in GUITAR_SUFFIXES}
            if entries.keys() != sources.keys():
                raise ValueError('已安装的清单缺少服务器吉他三件套')
            for role, item in entries.items():
                if returned / item['path'] != targets[role]:
                    raise ValueError('服务器吉他三件套路径与固定位置不符')
            record = dict(version=2, server_sha256={r: i['sha256'] for r, i in entries.items()},
                          local_sha256=local)
        elif snapshot.get('version', 1) == 1:
            record = dict(server=entry['sha256'], local=local['guitar_pdf'])
        else:
            raise ValueError('未知的正式清单版本')
        marker = destination.with_suffix('.本机选法.json')
        files = {targets[role]: path for role, path in sources.items()}
        with tempfile.TemporaryDirectory(prefix='.本机跟谱-',dir=folder) as work:
            if 'follow' in snapshot:
                row,=(r for r in snapshot['follow']['songs'] if r['song']==label)
                _local_follow(returned,snapshot,row,job,sources,record,marker,Path(work),files)
                if any(digest(p)!=local[k] for k,p in sources.items()):
                    raise ValueError('重组跟谱期间三件套发生变化')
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
    return publish_pdf(program.parent, label, pdf, media, expected_server_pdf=expected_server_pdf,job=job)
