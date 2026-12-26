"""在同一把锁下提交服务器的成品、下载清单与查阅页。"""
from contextlib import contextmanager, nullcontext
import gzip
from hashlib import sha256
import json
import os
from pathlib import Path, PureWindowsPath
import re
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
            directory_source = source if source is not None and source.is_dir() else None
            if source is None:
                backup = stage / f'{index}.removed'
                os.replace(target, backup)
            elif directory_source:
                # Swap only a validated, self-contained release bundle. Keep the
                # old directory intact until every consumer has read back the new one.
                if target.exists():
                    backup = stage / f'{index}.previous'
                    os.replace(target, backup)
                try:
                    os.replace(source,target)
                except BaseException:
                    if backup:
                        os.replace(backup,target)
                    raise
            else:
                if target.is_file():
                    backup = stage / f'{index}.backup'
                    try:
                        os.link(target, backup)
                    except OSError:
                        shutil.copy2(target, backup)
                os.replace(source, target)
            applied.append((target, backup, directory_source))
        if verify is not None:
            verify()
    except BaseException:
        for target, backup, directory_source in reversed(applied):
            if directory_source:
                os.replace(target,directory_source)
            if backup is not None:
                os.replace(backup, target)
            elif not directory_source:
                target.unlink()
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
        if stage is None:
            continue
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
    rows=[addition['songs'][0] if row['song']==song else row for row in old['songs']]
    if not any(row['song']==song for row in old['songs']):
        rows.extend(addition['songs'])
    return dict(old,songs=rows),tree,addition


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


BINDING_FILES = frozenset({
    'piano.json.gz', 'score/project.json', 'score/guitar/repeat_plan.json',
    'score/guitar/printed_system_breaks.json', 'prepared/project.json',
    'prepared/guitar/repeat_plan.json', 'prepared/verification.json', 'prepared/实印边界.json',
})


def checked_member(base, relative):
    """Require a portable relative name and reject links, including dangling links."""
    base = Path(base).absolute()
    parts = relative.split('/')
    if (base.resolve() != base or any(not p or p in ('.', '..') or p.endswith((' ', '.'))
            or PureWindowsPath(p).is_reserved() or re.search(r'[\\:*?"<>|\x00-\x1f]', p)
            for p in parts)):
        raise ValueError('路径不安全 ' + relative)
    path = base
    for index, part in enumerate(parts):
        path /= part
        if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
            raise ValueError('路径中含链接 ' + relative)
        if index < len(parts)-1 and path.exists() and not path.is_dir():
            raise ValueError('路径的上级不是目录 ' + relative)
    if path.resolve() != path:
        raise ValueError('路径越界 ' + relative)
    return path


def release_target(workspace, song, target):
    if song != delivery_label(song) or '..' in Path(target).parts:
        raise ValueError('发布绑定曲名无效')
    workspace = Path(workspace).absolute()
    base = workspace / '可编辑工程' / song
    target = Path(target).absolute()
    if (not target.is_relative_to(base) or len(target.relative_to(base).parts) != 2
            or not re.fullmatch(r'[\w-][\w.-]*', target.parent.name)
            or target.name != 'release_v33'):
        raise ValueError('发布绑定目录必须位于该曲任务目录下')
    return checked_member(workspace, target.relative_to(workspace).as_posix())


def validate_release_bundle(base, song, hashes):
    """Check the complete standalone release against the ten products and two archives."""
    from instrumental_finalization_v2 import require_project_policy
    from accompaniment_policy import uses_motifs, KEY, voice_for, uses_shared_plan, uses_transcribed_strum
    from piano_v2_source import _digest

    base = Path(base).absolute()
    if base.resolve() != base or base.is_symlink() or not base.is_dir():
        raise ValueError('发布绑定暂存目录使用链接')
    paths = {}
    for path in base.rglob('*'):
        name = path.relative_to(base).as_posix()
        checked_member(base, name)
        if path.is_file():
            paths[name] = path
        elif not path.is_dir() or name not in ('prepared', 'prepared/guitar', 'score', 'score/guitar'):
            raise ValueError('发布绑定含无效文件 ' + name)
    if paths.keys() != BINDING_FILES | {'binding.json'}:
        raise ValueError('发布绑定文件不完整')
    binding = json.loads(paths['binding.json'].read_bytes())
    outputs = binding['outputs']
    version = binding.get(KEY)
    if (binding['song'] != song or binding.get('voice_policy_version') != voice_for(version)
            or hashes.keys() != V3_SUFFIXES.keys() | {'.musicxml', '.mxl'} or outputs != hashes
            or binding['contents'] != {k: file_digest(paths[k]) for k in BINDING_FILES}):
        raise ValueError('发布绑定的版本、成品或工程文件摘要不符')
    printed = binding['printed']
    project = json.loads(paths['prepared/project.json'].read_bytes())
    plan = json.loads(paths['prepared/guitar/repeat_plan.json'].read_bytes())
    ir = require_project_policy(project, version)
    packet = json.loads(gzip.decompress(paths['piano.json.gz'].read_bytes()))
    arrangement = packet['arrangement']
    piano_digest = sha256(json.dumps(arrangement, ensure_ascii=False, allow_nan=False,
                                     separators=(',', ':')).encode()).hexdigest()
    breaks = json.loads(paths['score/guitar/printed_system_breaks.json'].read_bytes())
    proof = json.loads(paths['prepared/verification.json'].read_bytes())
    boundary = json.loads(paths['prepared/实印边界.json'].read_bytes())
    report = project['instrumental_arrangement_v2']
    replay = project['arrangements']['guitar']['instrumental_voice_replay']
    tracks = printed['tracks']
    if (set(tracks) != {'mix_audio', 'guitar_audio', 'vocals_audio', 'accompaniment_audio'}
            or len({rec['name'].casefold() for rec in tracks.values()}) != 4):
        raise ValueError('实印四轨名称或角色错误')
    for role, rec in tracks.items():
        name = rec['name']
        if (not name.endswith('.mp3') or '/' in name or '\\' in name or ':' in name
                or rec['sha256'] != outputs['original_audio' if role == 'mix_audio' else role]):
            raise ValueError('实印音轨与成品不同 ' + role)
    if uses_motifs(version):
        from piano_v2_stage import verify_voice_snapshot
        from piano_v2_source import _instrumental, PianoClock
        from copy import deepcopy
        verify_voice_snapshot(printed, packet['polyphonic_ir'], arrangement)
        if uses_shared_plan(version):
            from piano_v2_stage import verify_shared
            verify_shared(printed,packet,arrangement['notes'])
            if (printed['protocol_digest']!=replay['performance_protocol']['digest']
                    or packet['accompaniment_v38']!=report['replay']['evidence']['accompaniment_v38']):
                raise ValueError('钢琴快照和实印演奏协议 5 不符')
        if uses_transcribed_strum(version):
            from piano_v2_stage import verify_strum_snapshot
            verify_strum_snapshot(printed,packet,packet['instrumental_arrangement_v2']['strum_groups'],
                                  arrangement['notes'],report)
        original = deepcopy(report)
        _instrumental(original, PianoClock(project['accepted_vocal_project']))
        bound_ir = original['replay']['evidence']['melody']['polyphonic_ir']
        if (packet['instrumental_arrangement_v2'].get(KEY) != version
                or any(packet['polyphonic_ir'][k] != bound_ir[k] for k in ('lead_voice','motif_voices'))):
            raise ValueError('钢琴快照与实印动机或主旋律不一致')
    if (printed.get('mode') != 'single' or printed.get(KEY) != version
            or printed.get('full_recording') is not True
            or type(printed['frames']) is not int or printed['frames'] <= 0
            or printed['source_sha256'] != binding['contents']['score/project.json']
            or printed['prepared_sha256'] != binding['contents']['prepared/project.json']
            or printed['route_sha256'] != binding['contents']['prepared/guitar/repeat_plan.json']
            or printed['pdf_sha256'] != outputs['guitar_pdf'] or printed['midi_sha256'] != outputs['guitar_midi']
            or printed['cache_sha256'] != ir['cache_sha256']
            or printed['voice_sha256'] != _digest(project['accepted_vocal_project'])
            or printed['timeline_sha256'] != _digest(plan['actual_measure_timeline'])
            or printed['harmony_digest'] != project['harmony_v2']['digest']
            or plan.get('prepared_harmony_digest', printed['harmony_digest']) != printed['harmony_digest']
            or breaks['project_sha256'] != printed['prepared_sha256']
            or breaks['route_sha256'] != printed['route_sha256']
            or proof.get('passed') is not True or boundary.get('passed') is not True
            or breaks['paper_width_mm'] != proof['paper_width_mm']
            or breaks['measures'] != [row['source_measures'] for row in proof['layout_rows']]
            or printed['evidence_digest'] != report['evidence_digest']
            or binding['evidence'] != printed['evidence_digest'] or binding['arrangement'] != report['digest']
            or binding['seed'] != replay['sha256'] or binding['protocol'] != replay['performance_protocol']['digest']
            or packet['song'] != song or packet['binding'] != printed or packet['tracks'] != tracks
            or arrangement['song'] != song or arrangement['binding'] != printed
            or packet['arrangement_sha256'] != binding['piano'] or piano_digest != binding['piano']
            or _digest(packet['accepted_vocal_project']) != printed['voice_sha256']
            or _digest(packet['actual_measure_timeline']) != printed['timeline_sha256']):
        raise ValueError('实印工程、钢琴工程与发布绑定不符')
    return binding


# 24 首四轨修订账本封存后另行定稿的历史工程，只在发布层保护。
FROZEN_RELEASES = frozenset({'孙燕姿 - 当冬夜渐暖'})


def require_refreshable(snapshot, song, *, first_install=False):
    """The sealed historical revision cohort is immutable, including standalone releases."""
    from guitar_audio_revisions import BASE_AUDIO_V2, PREVIOUS, baseline, seal_v2
    ledger = snapshot.get('guitar_audio_revisions', {})
    rows = ledger.get('songs', {})
    if (ledger.get('version') != 2 or ledger != seal_v2(PREVIOUS, rows) or baseline(rows) != BASE_AUDIO_V2
            or song.casefold() in {s.casefold() for s in rows}
            or (not first_install and song.casefold() in {s.casefold() for s in FROZEN_RELEASES})
            or song in snapshot.get('editors', {})):
        raise ValueError('历史曲目、编辑器绑定或未核准的修订账本禁止覆盖')


def check_refresh_request(workspace, task_path):
    from piano_v2_source import manifest_path, RECEIVED
    workspace = Path(workspace).resolve()
    song = Path(task_path).resolve().parent.parent.name
    for folder in (workspace/'主机回传', workspace/RECEIVED):
        if folder.is_dir():
            manifest = manifest_path(folder)
            if manifest.is_file():
                snapshot = json.loads(manifest.read_bytes())
                require_refreshable(snapshot,song)
                return
    raise ValueError('重编前缺少可核对冻结曲目的正式清单')


def staged_task(stage, target_release, binding):
    task_path = target_release.parent/'task.json'
    task = json.loads(task_path.read_bytes())
    candidate = Path(task['candidate_project_path']).resolve(strict=True)
    if (not candidate.is_relative_to(task_path.parent.resolve()) or
            candidate.name!='project.json' or file_digest(candidate)!=task.get('candidate_sha256')
            or task['candidate_sha256']!=binding['printed']['source_sha256']):
        raise ValueError('发布期间候选工程已变化')
    task.update(status='generated',project_path=str(candidate),published_project_path=str(candidate),
                published_sha256=task['candidate_sha256'])
    for key in ('melody_preview','music_review'):
        if 'candidate_'+key in task:
            task[key] = task.pop('candidate_'+key)
    for key in ('candidate_project_path','candidate_sha256'):
        task.pop(key,None)
    new = stage/'task.json'
    new.write_text(json.dumps(task,ensure_ascii=False,indent=2),encoding='utf8')
    return new,task_path


def installed_release(workspace, song, *, expected=None):
    """Return the unique owned binding. Never retire a task or an unverified directory."""
    base = checked_member(workspace, '可编辑工程/'+song)
    matches = []
    for path in base.glob('*/release_v33/binding.json'):
        folder = release_target(workspace, song, path.parent)
        existing = json.loads(checked_member(folder,'binding.json').read_bytes())
        hashes = existing['outputs']
        if expected is not None and any(hashes.get(k)!=v for k,v in expected.items()):
            continue
        validate_release_bundle(folder, song, hashes)
        for ext in ('.musicxml','.mxl'):
            score = checked_member(workspace, f'钢琴工程归档/{song}/{song}_钢琴弹唱谱{ext}')
            if not score.is_file() or file_digest(score) != hashes[ext]:
                raise ValueError('原钢琴归档与独立工程不一致')
        matches.append(folder)
    if len(matches)>1 or (expected is not None and not matches):
        raise ValueError('原十件套缺少唯一有效的独立发布绑定')
    return matches[0] if matches else None


def publish_new_v3(workspace, song, files, scores, hashes, pages, previous_digest, *,
                   dry_run=False, follow_stage=None, binding_stage=None, verify=None, promote_candidate=False):
    """Append or refresh one audited release under the delivery lock. Commit the manifest last."""
    workspace = Path(workspace).resolve()
    root = checked_member(workspace, '主机回传')
    library = root / '乐谱'
    archive = workspace / '钢琴工程归档'
    if (song != delivery_label(song) or not song or files.keys() != V3_SUFFIXES.keys()
            or scores.keys() != {'.musicxml', '.mxl'} or pages.keys() != set(ALL_PDFS)
            or hashes.keys() != files.keys() | scores.keys()):
        raise ValueError('新曲文件或验收记录不完整')
    checked_member(root, '.lock')
    checked_member(root, SNAPSHOT)
    lock = nullcontext() if dry_run else delivery_lock(root)
    with lock, (nullcontext() if dry_run else TemporaryDirectory(prefix='.新曲-', dir=root)) as temp:
        stage = None if dry_run else Path(temp)
        if file_digest(root / SNAPSHOT) != previous_digest:
            raise ValueError('正式清单已换版')
        prior = json.loads((root / SNAPSHOT).read_bytes())
        validate_snapshot(prior)
        existing = [r for r in prior['files'] if r['song'].casefold()==song.casefold()]
        if prior['version'] != 3 or any(r['song'] != song for r in existing):
            raise ValueError('需要第三版清单和完全匹配的曲目名称')
        old_release = None
        if existing:
            require_refreshable(prior, song)
            if not binding_stage or not follow_stage or not prior.get('follow'):
                raise ValueError('原位刷新必须同时提供工程绑定和跟谱')
            expected = {item['role']:item['sha256'] for item in existing}
            for item in existing:
                if file_digest(checked_member(root,item['path'])) != item['sha256']:
                    raise ValueError('原十件套文件已变动')
            old_release = installed_release(workspace, song, expected=expected)
        if binding_stage is not None:
            source_release, target_release = binding_stage
            target_release = release_target(workspace, song, target_release)
            if target_release.exists() and target_release != old_release:
                raise ValueError('发布绑定目录已存在')
            binding = validate_release_bundle(source_release, song, hashes)
            for other in target_release.parents[1].glob('*/*/binding.json'):
                if other.parent == old_release:
                    continue
                prior_binding = json.loads(checked_member(workspace, other.relative_to(workspace).as_posix()).read_bytes())
                if prior_binding.get('song') == song and all(
                        prior_binding.get('outputs', {}).get(k) == hashes[k] for k in files):
                    raise ValueError('该曲已有匹配十件套的绑定')
        _check_installed(root,prior)
        follow,tree,addition=_merge_follow(prior,follow_stage,song,files)
        targets = [library/song, archive/song]
        if addition:
            targets.append(root/'跟谱'/addition['songs'][0]['id'])
        for folder in targets:
            if checked_member(workspace, folder.relative_to(workspace).as_posix()).exists() != bool(existing):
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
            source = Path(source)
            if source.suffix.lower() != target.suffix:
                raise ValueError('成品类型错误 ' + name)
            copy = source if dry_run else stage / name
            if not dry_run:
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
            if not dry_run:
                changes.append((copy, target))
        snapshot = render_library(library, entries, row_source=prior['html'], reported=counts,
                                  relative_paths=relative, editors=prior['editors'],
                                  history_source=prior['history_html'],follow=follow)
        _carry_revisions(prior, snapshot)
        if addition:
            changes.extend(_follow_changes(stage,root,tree,addition))
            if existing:
                from returned_catalogue import follow_assets
                old_row, = [r for r in prior['follow']['songs'] if r['song']==song]
                old_paths = {i['path'] for i in follow_assets(dict(runtime=[],songs=[old_row]))}
                current_paths = {i['path'] for i in follow_assets(addition)}
                for name in sorted(old_paths-current_paths):
                    changes.append((None,checked_member(root,name)))
        if binding_stage is not None and not dry_run:
            pack = stage / 'release_v33'
            for name in [*sorted(BINDING_FILES), 'binding.json']:
                copy = pack / name
                copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(checked_member(source_release, name), copy)
            if validate_release_bundle(pack, song, hashes) != binding:
                raise ValueError('发布绑定在复制期间发生变化')
            changes.append((pack,target_release))
            if promote_candidate:
                changes.append(staged_task(stage,target_release,binding))
            if old_release and old_release != target_release:
                changes.append((None,old_release))
        if ([r for r in snapshot['files'] if r['song'] != song] != [r for r in prior['files'] if r['song'] != song]
                or snapshot['songs'] != prior['songs'] + int(not existing) or snapshot['editors'] != prior['editors']):
            raise ValueError('原有成品或编辑器绑定发生变化')
        if file_digest(root / SNAPSHOT) != previous_digest:
            raise ValueError('准备新曲期间正式清单已换版')
        if not dry_run:
            changes.extend(stage_indexes(stage, workspace, root, snapshot))
            for _, dest in changes:
                checked_member(workspace, dest.relative_to(workspace).as_posix())
            if binding_stage is not None and target_release.exists() and target_release != old_release:
                raise ValueError('提交前发布绑定目录已存在')
            replace_files(stage, changes, verify=verify)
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
