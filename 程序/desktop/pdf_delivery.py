"""在同一把锁下提交服务器的成品、下载清单与查阅页。"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from returned_catalogue import (ALL_PDFS, ROLE_SUFFIXES, V3_SUFFIXES, PIANO_SUFFIXES, SNAPSHOT,
                                delivery_filename, validate_snapshot, render_library,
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


def replace_files(stage, replacements, *, verify=None):
    """同一文件系统内替换文件，调用方持锁。发生异常时按提交的反序恢复。"""
    applied = []
    created = []
    try:
        for index, (source, target) in enumerate(replacements):
            missing=[]
            directory=target.parent
            while not directory.exists():
                missing.append(directory)
                directory=directory.parent
            for directory in reversed(missing):
                directory.mkdir()
                created.append(directory)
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
        if verify is not None:
            verify()
    except BaseException:
        for target, backup in reversed(applied):
            if backup is None:
                target.unlink()
            else:
                os.replace(backup, target)
        for directory in reversed(created):
            if not any(directory.iterdir()):
                directory.rmdir()
        raise


def publish(workspace, song, target, files, *, page_counts=None, follow_stage=None):
    """files 按清单角色提供已校验的七个或十个导出文件。"""
    workspace = Path(workspace).resolve()
    target = Path(target).resolve(strict=True)
    if files.keys() not in (ROLE_SUFFIXES.keys(), V3_SUFFIXES.keys()):
        raise ValueError('正式成品角色不齐全')
    paths = {role: Path(path).resolve(strict=True) for role, path in files.items()}
    pages = {Path(path).resolve(): count for path, count in (page_counts or {}).items()}
    suffixes=V3_SUFFIXES if 'piano_pdf' in files else ROLE_SUFFIXES
    if len(set(paths.values())) != len(suffixes):
        raise ValueError('不同角色指向同一个成品文件')
    for role, path in paths.items():
        if not path.is_file() or not path.is_relative_to(target) or path.suffix.lower() != Path(suffixes[role]).suffix:
            raise ValueError(f'回传成品路径或类型无效：{path}')
        if role in ALL_PDFS:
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

            prior=json.loads((root/SNAPSHOT).read_bytes()) if (root/SNAPSHOT).exists() else {}
            if prior.get('follow'):
                validate_snapshot(prior)
                _check_installed(root,prior)
            follow,tree,addition=_merge_follow(prior,follow_stage,label,roles)
            snapshot = render_snapshot(workspace, label, reported, staged=roles,follow=follow)
            if prior.get('follow'):
                untouched=lambda snap:[f for f in snap['files'] if f['song']!=label]
                if untouched(snapshot)!=untouched(prior) or snapshot['editors']!=prior['editors']:
                    raise ValueError('单曲更新改变了其他成品或编辑器绑定')
            _carry_revisions(prior, snapshot)
            if addition:
                replacements.extend(_follow_changes(stage,root,tree,addition))
            history = stage / '查阅.html'
            manifest = stage / SNAPSHOT
            history.write_bytes(snapshot['history_html'].encode('utf-8'))
            manifest.write_text(json.dumps(snapshot, ensure_ascii=False), 'utf-8')
            obsolete = [dest / name for name in ('吉他伴奏谱.pdf', '吉他弹唱谱.pdf',
                        f'{label}_吉他伴奏谱.pdf', '人声简谱.pdf') if (dest / name).is_file()]
            replacements.extend((None, old) for old in obsolete)
            # SFTP clients reopen the manifest when a download disagrees. Expose it last.
            replacements.extend(((history, root / history.name), (manifest, root / manifest.name)))
            if snapshot['version'] == 3:
                replacements[-2:] = stage_indexes(stage, workspace, root, snapshot)
            dest.mkdir(exist_ok=True)
            try:
                replace_files(stage, replacements)
            except BaseException:
                if not any(dest.iterdir()):
                    dest.rmdir()
                raise
    return snapshot

def _carry_revisions(prior, snapshot):
    # Re-rendering the index or appending a song must not erase a prior revision.
    ledger = prior.get('guitar_audio_revisions')
    if ledger is None:
        return
    from guitar_audio_revisions import ROLES_V1, ROLES_V2
    roles = {1:ROLES_V1, 2:ROLES_V2}.get(ledger.get('version'))
    if not roles or any(set(r['new']) != set(roles) for r in ledger['songs'].values()):
        raise ValueError('修订账本的版本或角色不符')
    live = {(r['song'], r['role']): r['sha256'] for r in snapshot['files']}
    for song, row in ledger['songs'].items():
        if any(live.get((song, k)) != row['new'][k] for k in roles):
            raise ValueError('不能单独替换账本中的吉他声音 ' + song)
    snapshot['guitar_audio_revisions'] = ledger


def stage_indexes(stage, workspace, root, snapshot):
    blob = json.dumps(snapshot, ensure_ascii=False).encode('utf-8')
    changes = []
    for i,(dest, content) in enumerate((
        (root/'查阅.html', snapshot['history_html'].encode()),
        (root/'全部乐谱.html', snapshot['library_html'].encode()),
        (workspace/'全部乐谱.html', snapshot['html'].encode()),
        (root/'manifest.json', blob), (root/'全部乐谱.download.json', blob), (root/SNAPSHOT, blob))):
        temp = stage/f'index-{i}'
        temp.write_bytes(content)
        changes.append((temp, dest))
    return changes


def publish_piano_library(workspace, additions, editors, previous_digest, *, dry_run=False):
    """Commit the piano supplements, editable scores and indexes under one delivery lock.

    additions maps each song to a verified directory and audit record. Never enumerate
    historical directories. Only the existing manifest can designate a live song.
    """
    workspace = Path(workspace).resolve()
    root = workspace/'主机回传'
    library = root/'乐谱'
    with delivery_lock(root), TemporaryDirectory(prefix='.钢琴-', dir=root) as temp:
        stage = Path(temp)
        if file_digest(root/SNAPSHOT) != previous_digest:
            raise ValueError('正式清单已换版，停止本次发布')
        prior = json.loads((root/SNAPSHOT).read_bytes())
        validate_snapshot(prior)
        if prior['version']!=2 or set(additions)!={r['song'] for r in prior['files']}:
            raise ValueError('钢琴库与原曲目不一致')
        entries, pages, relative, changes = {}, {}, {}, []
        for item in prior['files']:
            song, role = item['song'], item['role']
            path = root/item['path']
            if (path.parent!=library/song or path.name!=delivery_filename(song,role)
                    or path.is_symlink() or path.parent.is_symlink() or file_digest(path)!=item['sha256']):
                raise ValueError('原有成品不匹配 '+item['path'])
            entries.setdefault(song,{})['original_audio' if role=='mix_audio' else role] = path
            if 'pages' in item:
                pages[path] = item['pages']
        archive = workspace/'钢琴工程归档'
        for song,(folder, report) in additions.items():
            if report['song']!=song or song!=delivery_label(song):
                raise ValueError(song)
            for ext, role in (('.mid','piano_midi'),('.mp3','piano_audio'),('.pdf','piano_pdf'),
                              ('.musicxml',None),('.mxl',None)):
                filename = f'{song}_钢琴弹唱谱{ext}'
                dest = (library/song if role else archive/song)/filename
                if dest.exists() or dest.is_symlink() or dest.parent.is_symlink() or archive.is_symlink():
                    raise ValueError('钢琴目标已存在或目录异常 '+str(dest))
                copy = stage/filename
                shutil.copyfile(folder/('钢琴弹唱谱'+ext), copy)
                if file_digest(copy)!=report['files'][ext]['sha256']:
                    raise ValueError('暂存校验失败 '+filename)
                changes.append((copy,dest))
                if role:
                    entries[song][role]=copy
                    relative[copy]=dest.relative_to(root).as_posix()
                    if role=='piano_pdf':
                        pages[copy]=report['pages']
        if not editors.keys()<=entries.keys() or len(set(editors.values()))!=len(editors):
            raise ValueError('编辑入口绑定异常')
        snapshot = render_library(library, entries, row_source=prior['html'], reported=pages,
                                  relative_paths=relative, editors=editors, history_source=prior.get('history_html',''))
        checks = {i['path']:i['sha256'] for i in snapshot['files']}
        if any(checks.get(i['path'])!=i['sha256'] for i in prior['files']):
            raise ValueError('原有文件摘要改变')
        if not dry_run:
            changes.extend(stage_indexes(stage, workspace, root, snapshot))
            created = []
            try:
                for path in [archive, *(archive/song for song in additions)]:
                    if not path.exists():
                        path.mkdir()
                        created.append(path)
                replace_files(stage, changes)
            except BaseException:
                for path in reversed(created):
                    if not any(path.iterdir()):
                        path.rmdir()
                raise
        return snapshot

def _safe(base,relative):
    base=Path(base).absolute()
    path=base/relative
    if not path.resolve().is_relative_to(base.resolve()) or path.resolve()!=path.absolute():
        raise ValueError('跟谱路径越界或使用链接 '+relative)
    return path


def _check_follow_files(files, song, paths):
    if set(files) != set(V3_SUFFIXES) or files.keys() != paths.keys():
        raise ValueError('试听页缺少十件成品 ' + song)
    for role, path in paths.items():
        if files[role]['sha256'] != file_digest(path):
            raise ValueError(f'试听页成品摘要不同 {song} {role}')


def _pack_follow(folder, songs):
    """Read the output tree of write_song, optionally pinned by follow.json."""
    from returned_catalogue import follow_id, FOLLOW_PARTS
    folder=Path(folder).resolve(strict=True)
    tree=folder/'跟谱' if (folder/'跟谱').is_dir() else folder
    if tree.is_symlink():
        raise ValueError('跟谱目录不能为链接')
    runtime=[]
    for name in ('player.css','player.js'):
        path=_safe(tree,'runtime/'+name)
        runtime.append(dict(path='跟谱/runtime/'+name,bytes=path.stat().st_size,sha256=file_digest(path)))
    rows=[]
    for song in songs:
        code=follow_id(song)
        prefix=f'跟谱/{code}/'
        entry=_safe(tree,code+'/试听.html')
        tag='<script type="application/json" id="score-data">'
        text=entry.read_text(encoding='utf8')
        if text.count(tag)!=1:
            raise ValueError('试听页缺少唯一曲目数据')
        embedded=json.loads(text.split(tag,1)[1].split('</script>',1)[0])
        if embedded['meta']['song_id']!=code or set(embedded['parts'])!=set(FOLLOW_PARTS):
            raise ValueError('试听页曲目或谱种不符')
        _check_follow_files(embedded['meta']['files'], song, songs[song])
        parts={}
        for kind in FOLLOW_PARTS:
            name=f'{kind}/follow_{kind}.json'
            path=_safe(tree,code+'/'+name)
            data=json.loads(path.read_bytes())
            if (data.get('part')!=kind or data.get('song_id')!=code or data.get('schema_version')!=1
                    or data.get('fixture') or embedded['parts'][kind]!=data
                    or embedded['meta']['files'][kind+'_pdf']['sha256']!=data['pdf_sha256']):
                raise ValueError('跟谱身份错误或使用测试样页 '+song)
            images=[dict(path=prefix+kind+'/'+p['image'],sha256=p['sha256']) for p in data['pages']]
            parts[kind]=dict(data=prefix+name,sha256=file_digest(path),pdf_sha256=data['pdf_sha256'],images=images)
        rows.append(dict(song=song,id=code,entry=prefix+'试听.html',entry_sha256=file_digest(entry),parts=parts))
    bundle=dict(version=1,runtime=runtime,songs=rows)
    pin=folder/'follow.json'
    if pin.exists() and json.loads(pin.read_bytes())!=bundle:
        raise ValueError('暂存内容与跟谱发布摘要不符')
    return tree,bundle


def _follow_changes(stage,root,tree,bundle):
    from returned_catalogue import follow_assets
    changes=[]
    for i,item in enumerate(follow_assets(bundle)):
        name=item['path']
        path=_safe(tree,name.removeprefix('跟谱/'))
        dest=_safe(root,name)
        if file_digest(path)!=item['sha256'] or item.get('bytes',path.stat().st_size)!=path.stat().st_size:
            raise ValueError('跟谱资源损坏 '+name)
        if dest.is_file() and file_digest(dest)==item['sha256']:
            continue
        copy=stage/f'follow-{i}'
        shutil.copyfile(path,copy)
        if file_digest(copy)!=item['sha256']:
            raise ValueError('跟谱复制失败 '+name)
        changes.append((copy,dest))
    return changes


def _check_installed(root,prior):
    from returned_catalogue import follow_assets
    if 'follow' in prior:
        for item in follow_assets(prior['follow']):
            path=_safe(root,item['path'])
            if (not path.is_file() or file_digest(path)!=item['sha256']
                    or ('bytes' in item and path.stat().st_size!=item['bytes'])):
                raise ValueError('已发布跟谱资源损坏 '+item['path'])


def _merge_follow(prior,folder,song,files):
    old=prior.get('follow')
    if folder is None:
        if old:
            expected = {f['role']:f['sha256'] for f in prior['files'] if f['song'] == song}
            if expected != {k:file_digest(v) for k,v in files.items()}:
                raise ValueError('成品发生变化，必须同时更新试听页')
        return old,None,None
    tree,addition=_pack_follow(folder,{song:files})
    if not old:
        return addition,tree,addition
    if {i['path']:i for i in old['runtime']}!={i['path']:i for i in addition['runtime']}:
        raise ValueError('单曲发布不能替换全库播放器')
    kept=[row for row in old['songs'] if row['song']!=song]
    return dict(old,songs=kept+addition['songs']),tree,addition


def publish_follow_library(workspace, follow_stage, previous_digest, *, dry_run=False):
    """The stage holds 跟谱/runtime and 跟谱/<id>, or is 跟谱 itself."""
    workspace=Path(workspace).resolve()
    root=workspace/'主机回传'
    with delivery_lock(root), TemporaryDirectory(prefix='.跟谱-',dir=workspace) as tmp:
        stage=Path(tmp)
        if stage.stat().st_dev!=root.stat().st_dev:
            raise ValueError('跟谱暂存与正式目录必须位于同一卷')
        if file_digest(root/SNAPSHOT)!=previous_digest:
            raise ValueError('正式清单已换版')
        prior=json.loads((root/SNAPSHOT).read_bytes())
        validate_snapshot(prior)
        if prior['version']!=3:
            raise ValueError('跟谱要求十件套清单')
        entries,pages={},{}
        for item in prior['files']:
            path=_safe(root,item['path'])
            entries.setdefault(item['song'],{})[item['role']]=path
            if 'pages' in item:
                pages[path]=item['pages']
        tree,follow=_pack_follow(follow_stage,entries)
        snapshot=render_library(root/'乐谱',entries,row_source=prior['html'],reported=pages,
                                editors=prior['editors'],history_source=prior['history_html'],follow=follow)
        _carry_revisions(prior, snapshot)
        if snapshot['files']!=prior['files'] or snapshot['editors']!=prior['editors']:
            raise ValueError('跟谱发布改变了成品或编辑器绑定')
        changes=_follow_changes(stage,root,tree,follow)
        if not dry_run:
            replace_files(stage,changes+stage_indexes(stage,workspace,root,snapshot))
        return snapshot


def refresh_player(workspace, expected):
    """Publish only the three catalogue pages and manifests. Recheck every old file first."""
    workspace=Path(workspace).resolve()
    root=workspace/'主机回传'
    with delivery_lock(root), TemporaryDirectory(prefix='.试听-', dir=root) as tmp:
        if file_digest(root/SNAPSHOT)!=expected:
            raise ValueError('清单已更改')
        prior=json.loads((root/SNAPSHOT).read_bytes())
        validate_snapshot(prior)
        if prior['version']!=3:
            raise ValueError('需要十件套清单')
        _check_installed(root,prior)
        entries, pages = {}, {}
        for item in prior['files']:
            path=root/item['path']
            entries.setdefault(item['song'],{})[item['role']]=path
            if 'pages' in item:
                pages[path]=item['pages']
        snapshot=render_library(root/'乐谱', entries, row_source=prior['html'], reported=pages,
                                editors=prior.get('editors'), history_source=prior['history_html'],follow=prior.get('follow'))
        _carry_revisions(prior, snapshot)
        if snapshot['files']!=prior['files'] or snapshot['editors']!=prior['editors']:
            raise ValueError('试听更新改变了正式文件或编辑器绑定')
        stage=Path(tmp)
        replace_files(stage,stage_indexes(stage,workspace,root,snapshot))
        return file_digest(root/SNAPSHOT)


def publish_new_v3(workspace, song, files, scores, hashes, pages, previous_digest, *, dry_run=False, follow_stage=None):
    """Append one audited ten-file export and both editable scores. Commit the manifest last."""
    workspace = Path(workspace).resolve()
    root = workspace / '主机回传'
    library = root / '乐谱'
    archive = workspace / '钢琴工程归档'
    if (song != delivery_label(song) or not song or files.keys() != V3_SUFFIXES.keys()
            or scores.keys() != {'.musicxml', '.mxl'} or pages.keys() != set(ALL_PDFS)
            or hashes.keys() != files.keys() | scores.keys()):
        raise ValueError('新曲文件或验收记录不完整')
    with delivery_lock(root), TemporaryDirectory(prefix='.新曲-', dir=root) as temp:
        stage = Path(temp)
        if file_digest(root / SNAPSHOT) != previous_digest:
            raise ValueError('正式清单已换版')
        prior = json.loads((root / SNAPSHOT).read_bytes())
        validate_snapshot(prior)
        if prior['version'] != 3 or any(r['song'].casefold() == song.casefold() for r in prior['files']):
            raise ValueError('只能在第三版清单中新增歌曲')
        _check_installed(root,prior)
        follow,tree,addition=_merge_follow(prior,follow_stage,song,files)
        for base in (library, archive):
            if base.is_symlink() or (base / song).exists() or (base / song).is_symlink():
                raise ValueError('新曲目录已存在或路径异常')
        entries, counts, relative = {}, {}, {}
        for item in prior['files']:
            path = root / item['path']
            if path.is_symlink() or path.parent.is_symlink():
                raise ValueError('历史成品路径异常')
            entries.setdefault(item['song'], {})[item['role']] = path
            if 'pages' in item:
                counts[path] = item['pages']
        entries[song] = {}
        changes = []
        for key, source in {**files, **scores}.items():
            name = delivery_filename(song, key) if key in files else f'{song}_钢琴弹唱谱{key}'
            target = (library if key in files else archive) / song / name
            copy = stage / name
            if Path(source).suffix.lower() != copy.suffix:
                raise ValueError('成品类型错误 ' + name)
            shutil.copyfile(source, copy)
            if file_digest(copy) != hashes[key]:
                raise ValueError('成品与验收摘要不同 ' + name)
            if key in ALL_PDFS:
                with copy.open('rb') as stream:
                    if stream.read(5) != b'%PDF-':
                        raise ValueError('无法识别谱面 ' + name)
                counts[copy] = pages[key]
            if key in files:
                entries[song][key] = copy
                relative[copy] = target.relative_to(root).as_posix()
            changes.append((copy, target))
        snapshot = render_library(library, entries, row_source=prior['html'], reported=counts,
                                  relative_paths=relative, editors=prior['editors'],
                                  history_source=prior['history_html'],follow=follow)
        _carry_revisions(prior, snapshot)
        if addition:
            changes.extend(_follow_changes(stage,root,tree,addition))
        if ([r for r in snapshot['files'] if r['song'] != song] != prior['files']
                or snapshot['songs'] != prior['songs'] + 1 or snapshot['editors'] != prior['editors']):
            raise ValueError('原有成品或编辑器绑定发生变化')
        if not dry_run:
            changes.extend(stage_indexes(stage, workspace, root, snapshot))
            created = []
            try:
                for folder in (archive, archive / song, library / song):
                    if not folder.exists():
                        folder.mkdir()
                        created.append(folder)
                replace_files(stage, changes)
            except BaseException:
                for folder in reversed(created):
                    if not any(folder.iterdir()):
                        folder.rmdir()
                raise
        return snapshot

def _protected_guitar_update(workspace, root, snapshot):
    from returned_catalogue import follow_assets
    archive = workspace/'钢琴工程归档'
    archived = {p.relative_to(archive).as_posix():file_digest(p)
                for p in archive.rglob('*') if p.is_file()}
    protected = {f['path']:f['sha256'] for f in snapshot['files']
                 if f['role'] not in ('guitar_midi', 'guitar_audio')}
    assets = {f['path']:f['sha256'] for f in follow_assets(snapshot['follow'])
              if not f['path'].endswith('/试听.html')}
    if (len(protected), len(archived), sum(p.endswith('.webp') for p in assets),
            sum(p.endswith('.json') for p in assets), len(snapshot['editors'])) != (192,48,403,72,20):
        raise ValueError('受保护的成品、归档、跟谱或编辑器数量不符')
    for name, digest in {**protected, **assets}.items():
        if file_digest(_safe(root, name)) != digest:
            raise ValueError('受保护的文件摘要不符 ' + name)
    return protected, archived, assets, snapshot['editors']


def publish_guitar_audio_library(workspace, batch, previous_digest, *, dry_run=True):
    """Publish a complete isolated v2 build under the existing server delivery lock."""
    from copy import deepcopy
    import guitar_audio_revisions as revisions
    from score_audio_delivery import validate_mp3
    from score_follow_build import recompose, read_parts, entry_metadata
    import soundfile as sf

    workspace, batch = Path(workspace).resolve(), Path(batch).resolve(strict=True)
    root = workspace/'主机回传'
    with delivery_lock(root), TemporaryDirectory(prefix='.吉他声音-', dir=root) as tmp:
        stage = Path(tmp)
        if previous_digest != revisions.BASE or file_digest(root/SNAPSHOT) != previous_digest:
            raise ValueError('正式清单已换版')
        prior = json.loads((root/SNAPSHOT).read_bytes())
        validate_snapshot(prior)
        if prior['version'] != 3 or prior['songs'] != 24:
            raise ValueError('需要完整的 24 首十件套')
        frozen = _protected_guitar_update(workspace, root, prior)
        ledger = json.loads(_safe(batch, revisions.LEDGER).read_bytes())
        rows = ledger['songs']
        if ledger != revisions.seal(previous_digest, rows) or set(rows) != {f['song'] for f in prior['files']}:
            raise ValueError('吉他声音修订账本范围或摘要不符')
        changes, entries, counts, relative = [], {}, {}, {}
        target = deepcopy(prior['files'])

        def stage_file(name, expected):
            copy = stage/name
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(_safe(batch, name), copy)
            if file_digest(copy) != expected:
                raise ValueError('吉他修订暂存件损坏 ' + name)
            changes.append((copy, _safe(root, name)))
            return copy

        for item in target:
            song, role, name = item['song'], item['role'], item['path']
            path = _safe(root, name)
            if role in revisions.ROLES:
                row = rows[song]
                if file_digest(path) != item['sha256'] or item['sha256'] != row['old'][role]:
                    raise ValueError('旧吉他文件与账本不符 ' + song)
                item['sha256'] = row['new'][role]
                path = stage_file(name, item['sha256'])
                relative[path] = name
                if role == 'guitar_midi':
                    proof, _, _ = revisions.compare((root/name).read_bytes(), path.read_bytes())
                    if any(row[k] != v for k,v in proof.items()):
                        raise ValueError('吉他事件与账本不符 ' + song)
            if 'pages' in item:
                counts[path] = item['pages']
            entries.setdefault(song, {})[role] = path
        revisions.verify(ledger, target, stage)
        follow = deepcopy(prior['follow'])
        for record in follow['songs']:
            song, name = record['song'], record['entry']
            row, paths = rows[song], entries[song]
            old = _safe(root, name)
            if file_digest(old) != record['entry_sha256']:
                raise ValueError('原跟谱页损坏 ' + song)
            parts = read_parts(old.parent)
            frames = row['frames']
            vocals, rate = sf.read(paths['vocals_audio'], dtype='float32', always_2d=True)
            if (rate != 44100 or vocals.shape != (frames, 2)
                    or any(part['clock']['total_frames'] != frames for part in parts.values())):
                raise ValueError('人声或跟谱时钟不符 ' + song)
            validate_mp3(paths['guitar_audio'], frames, vocals=vocals, ceiling=.92)
            expected = recompose(old, parts, dict(row['new'], guitar_pdf=file_digest(paths['guitar_pdf'])))
            entry = stage_file(name, row['entry_sha256'])
            _check_follow_files(entry_metadata(entry)['files'], song, paths)
            if entry.read_bytes() != expected:
                raise ValueError('试听页与原跟谱数据不一致 ' + song)
            record['entry_sha256'] = row['entry_sha256']
        snapshot = render_library(root/'乐谱', entries, row_source=prior['html'], reported=counts,
                                  relative_paths=relative, editors=prior['editors'],
                                  history_source=prior['history_html'], follow=follow)
        snapshot['guitar_audio_revisions'] = ledger
        if snapshot['files'] != target or len(changes) != 72 or snapshot['editors'] != prior['editors']:
            raise ValueError('吉他声音更新改变了其他成品或编辑器绑定')
        changes.extend(stage_indexes(stage, workspace, root, snapshot))
        hashes = {dest:file_digest(src) for src,dest in changes}
        if len(hashes) != len(changes) or file_digest(root/SNAPSHOT) != previous_digest:
            raise ValueError('提交路径重复或清单换版')

        def verify():
            if any(file_digest(dest) != digest for dest,digest in hashes.items()):
                raise ValueError('吉他修订提交回读失败')
            if _protected_guitar_update(workspace, root, snapshot) != frozen:
                raise ValueError('受保护文件或编辑器绑定发生变化')

        if not dry_run:
            replace_files(stage, changes, verify=verify)
        return snapshot



def _protected_cbr(workspace, root, snapshot):
    from guitar_audio_revisions import AUDIO_ROLES_V2
    from returned_catalogue import follow_assets
    from copy import deepcopy
    import re

    frozen = {f['path']:f['sha256'] for f in snapshot['files'] if f['role'] not in AUDIO_ROLES_V2}
    parts = {f['path']:f['sha256'] for f in follow_assets(snapshot['follow'])
             if f['path'].endswith(('.webp', '.json'))}
    archive = workspace/'钢琴工程归档'
    archived = {p.relative_to(archive):file_digest(p) for p in archive.rglob('*') if p.is_file()}
    editors = deepcopy(snapshot['editors'])
    if (len(frozen), len(archived), sum(k.endswith('.json') for k in parts),
            len(parts), len(editors)) != (144,48,72,475,20):
        raise ValueError('冻结文件或编辑器数量异常')
    for name, digest in {**frozen, **parts}.items():
        if file_digest(_safe(root, name)) != digest:
            raise ValueError('冻结件损坏 ' + name)
    sources = workspace/'程序/HTML/runtime/default_right_hand_sources'
    projects = {}
    for version in editors.values():
        if not re.fullmatch('[0-9a-f]{16}', version):
            raise ValueError('右手工程标识错误')
        folder = _safe(sources, version)
        for path in folder.rglob('*'):
            if path.is_file():
                projects[path.relative_to(sources)] = file_digest(path)
    return frozen, archived, parts, editors, projects


def publish_cbr_audio_library(workspace, batch, previous_digest, *, dry_run=True):
    """Commit 96 recordings, 24 entries, two runtime files, then six indexes."""
    from copy import deepcopy
    import guitar_audio_revisions as rev
    from score_follow_build import RUNTIME, entry_metadata, read_parts, recompose_audio_revision
    from score_audio_delivery import validate_mp3
    import soundfile as sf

    workspace = Path(workspace).resolve()
    batch = Path(batch).resolve(strict=True)
    root = workspace/'主机回传'
    with delivery_lock(root), TemporaryDirectory(prefix='.cbr-', dir=root) as tmp:
        stage = Path(tmp)
        if previous_digest != rev.PREVIOUS or file_digest(root/SNAPSHOT) != previous_digest:
            raise ValueError('正式清单已换版')
        prior = json.loads((root/SNAPSHOT).read_bytes())
        validate_snapshot(prior)
        if prior['version'] != 3 or prior['songs'] != 24:
            raise ValueError('需要完整的 24 首十件套')
        _check_installed(root, prior)
        frozen = _protected_cbr(workspace, root, prior)
        previous = rev.verify(prior['guitar_audio_revisions'], prior['files'], root)
        ledger = json.loads(_safe(batch, rev.LEDGER).read_bytes())
        rows = ledger['songs']
        if ledger != rev.seal_v2(previous_digest, rows) or rows.keys() != previous.keys():
            raise ValueError('四轨修订范围或摘要不符')
        changes = []

        def stage_file(name, expected):
            copy = _safe(stage, name)
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(_safe(batch, name), copy)
            if file_digest(copy) != expected:
                raise ValueError('暂存件损坏 ' + name)
            changes.append((copy, _safe(root, name)))
            return copy

        snapshot = deepcopy(prior)
        paths = {}
        for item in snapshot['files']:
            song, role, name = item['song'], item['role'], item['path']
            path = _safe(root, name)
            if role in rev.AUDIO_ROLES_V2:
                if file_digest(path) != item['sha256']:
                    raise ValueError('原音轨损坏 ' + name)
                item['sha256'] = rows[song]['new'][role]
                path = stage_file(name, item['sha256'])
            paths.setdefault(song, {})[role] = path
        rev.verify(ledger, snapshot['files'], stage, fallback_root=root)
        for item in snapshot['follow']['runtime']:
            name = item['path']
            item['sha256'] = file_digest(RUNTIME/Path(name).name)
            item['bytes'] = stage_file(name, item['sha256']).stat().st_size
        for record in snapshot['follow']['songs']:
            song, name = record['song'], record['entry']
            row, files = rows[song], paths[song]
            old = _safe(root, name)
            parts = read_parts(old.parent)
            frames = row['frames']
            if any(part['clock']['total_frames'] != frames for part in parts.values()):
                raise ValueError('跟谱时钟不符 ' + song)
            vocals, _ = sf.read(files['vocals_audio'], dtype='float32', always_2d=True)
            hashes = {k:row['new'][k] for k in rev.AUDIO_ROLES_V2}
            for role in hashes:
                validate_mp3(files[role], frames, require_cbr=True,
                             vocals=vocals if role == 'guitar_audio' else None)
            entry = stage_file(name, row['entry_sha256'])
            if entry.read_bytes() != recompose_audio_revision(old, parts, hashes):
                raise ValueError('试听页与原跟谱数据不一致 ' + song)
            _check_follow_files(entry_metadata(entry)['files'], song, files)
            record['entry_sha256'] = row['entry_sha256']
        snapshot['guitar_audio_revisions'] = ledger
        validate_snapshot(snapshot)
        if len(changes) != 122:
            raise ValueError('四轨更新文件数不符')
        changes.extend(stage_indexes(stage, workspace, root, snapshot))
        hashes = {dest:file_digest(src) for src,dest in changes}
        if len(hashes) != 128 or file_digest(root/SNAPSHOT) != previous_digest:
            raise ValueError('提交路径重复或清单换版')

        def verify():
            if any(file_digest(dest) != expected for dest,expected in hashes.items()):
                raise ValueError('四轨提交回读失败')
            if _protected_cbr(workspace, root, snapshot) != frozen:
                raise ValueError('冻结件或右手工程发生变化')

        if not dry_run:
            replace_files(stage, changes, verify=verify)
        return snapshot
