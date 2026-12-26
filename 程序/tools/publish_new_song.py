"""从一次 worker 实印生成新曲十件套，或在 Windows 补收该曲工程。"""
import argparse
from dataclasses import dataclass
from datetime import datetime
import gzip
from importlib import import_module
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import quote
from uuid import uuid4
from zipfile import ZipFile

import platform_runtime
from accompaniment_policy import KEY, CURRENT, voice_for

PROGRAM = Path(__file__).resolve().parents[1]
ROOT = PROGRAM.parent
sys.path.insert(0, str(PROGRAM/'desktop'))
from pdf_delivery import (BINDING_FILES, checked_member, delivery_lock, publish_new_v3, release_target,
                          installed_release, replace_files, require_refreshable, validate_release_bundle)
from returned_catalogue import (ROLE_SUFFIXES, SNAPSHOT, V3_SUFFIXES, delivery_filename, delivery_label,
                                file_digest, validate_snapshot)

SCORES = ('.musicxml', '.mxl')
PIANO_ROLES = {'piano_pdf': '.pdf', 'piano_midi': '.mid', 'piano_audio': '.mp3'}
XSD_NAMES = ('musicxml.xsd', 'xlink.xsd', 'xml.xsd', 'container.xsd')


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    path.write_bytes(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2).encode())


def copy_checked(source, target, digest):
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    if file_digest(target) != digest:
        raise ValueError('复制时文件摘要变化 ' + str(source))


@dataclass
class Stage:
    song: str
    folder: Path
    score: Path
    target: Path
    meta: dict
    paths: dict
    project: dict
    plan: dict


def run_worker(workspace, request, request_dir):
    request_dir.mkdir(parents=True, exist_ok=True)
    path = request_dir / (uuid4().hex + '.json')
    save(path, request)
    status = path.with_suffix('.status.json')
    print('任务状态文件', status, flush=True)
    process = subprocess.run([platform_runtime.MODEL_PYTHON, '-B', '-X', 'utf8',
                              workspace/'程序/desktop/worker.py', '--request', path],
                             cwd=Path(request['destination']).parent if request.get('private_stage') else workspace,
                             env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
    state = read(status)
    print(state.get('summary') or state.get('message'), flush=True)
    result = state.get('result') or {}
    for key in ('task_path', 'text_folder', 'export_folder', 'version_warning'):
        if result.get(key):
            print(result[key], flush=True)
    if process.returncode or state.get('state') != 'complete':
        raise RuntimeError('制谱任务未通过，详见 ' + str(status))
    return result


def stage_request(request, parent):
    # Use the very same worker path as --stage-v3, with a per-publication destination.
    version = request.get(KEY, CURRENT)
    voice_for(version)
    return dict(request, stage_v3=True, destination=str(parent), private_stage=True,
                ymt3_policy='required', accompaniment_policy_version=version,
                format='pdf', auto_export=True, open_editor=False)


def load_stage(workspace, parent, result, *, expected_policy=None):
    import score_audio_delivery as audio
    import soundfile as sf
    from accompaniment_analysis import SongClock
    from instrumental_finalization_v2 import require_project_policy

    export = Path(result['staged_v3'])
    if (export.name != 'desktop_export.json' or export.parent.parent != parent
            or checked_member(parent, export.relative_to(parent).as_posix()) != export):
        raise ValueError('任务结果未指向本次暂存目录')
    folder = export.parent
    meta = read(export)
    info = read(checked_member(folder, '曲谱信息.json'))
    song = info['title']
    task = Path(result['task_path'])
    target = release_target(workspace, song, task.parent/'release_v33')
    project = Path(result['project_path'])
    if (task.name != 'task.json' or info['task_path'] != str(task) or result['title'] != song
            or project.name != 'project.json' or not project.is_relative_to(task.parent)
            or checked_member(task.parent, project.relative_to(task.parent).as_posix()) != project
            or info['source_project'] != str(project) or meta['source'] != str(project)
            or file_digest(project) != meta['source_sha256']):
        raise ValueError('任务、源工程与暂存曲名不一致')
    if (meta.get('passed') is not True or meta.get('full_recording') is not True
            or meta.get('playback_dynamics_version') != '2' or audio.PLAYBACK_DYNAMICS_VERSION != '2'):
        raise ValueError('新曲要求完整录音、吉他动态第 2 版及通过实印验收')
    prepared = checked_member(folder, 'prepared/project.json')
    route = checked_member(folder, 'prepared/guitar/repeat_plan.json')
    if file_digest(prepared) != meta['performance_sha256'] or file_digest(route) != meta['route_sha256']:
        raise ValueError('实印工程或演奏路线已变化')
    printed, plan = read(prepared), read(route)
    version = expected_policy or printed['instrumental_arrangement_v2'].get(KEY)
    require_project_policy(printed,version)
    if expected_policy is not None:
        require_project_policy(read(project), version)
    paths = {}
    for item in meta['files']:
        role = item.get('role')
        if not role:
            continue
        path = checked_member(folder, item['path'])
        if role in paths or path in paths.values() or file_digest(path) != item['sha256']:
            raise ValueError('暂存角色重复或文件摘要错误 ' + role)
        paths[role] = path
    if paths.keys() != ROLE_SUFFIXES.keys():
        raise ValueError('暂存七件套不完整')
    # The MIDI reader checks every note velocity against the v2 performance.
    audio.validate_delivery_midi(paths['guitar_midi'], *audio.delivery_parts(printed, print_plan=plan))
    frames = audio.audio_frames(SongClock(printed['accepted_vocal_project']), full_recording=True)
    vocals, _ = sf.read(paths['vocals_audio'], dtype='float32', always_2d=True)
    for role, path in paths.items():
        if role.endswith('_audio'):
            audio.validate_mp3(path, frames, require_cbr=True, vocals=vocals if role == 'guitar_audio' else None)
    return Stage(song, folder, project.parent, target, meta, paths, printed, plan)


def prepare_schemas(workspace, piano):
    source = Path(os.environ.get('MUSICXML_XSD_DIR') or workspace/'程序/data/musicxml40').expanduser()
    missing = [name for name in XSD_NAMES if not (source/name).is_file()]
    if missing:
        raise FileNotFoundError(f'{source} 缺少 {", ".join(missing)}，请设置 MUSICXML_XSD_DIR')
    (piano/'xsd').mkdir(parents=True)
    for name in XSD_NAMES:
        copy_checked(source/name, piano/'xsd'/name, file_digest(source/name))


def _engrave():
    """Run in a child so the build's cwd and audio/print settings cannot leak."""
    sys.path.insert(0, str(PROGRAM/'HTML'))
    import piano_v2_delivery as piano
    release = Path('release').resolve()
    out = Path('out/piano')
    piano.build(Path('piano.json.gz'), release=release)
    piano.verify(out)
    piano.recheck_attacks(out, release=release)


def build_piano(workspace, stage, piano):
    import piano_v2_stage
    import piano_v2_delivery
    from score_audio_delivery import validate_mp3_cbr_stream

    packet = piano/'piano.json.gz'
    piano_v2_stage.pack_export(stage.folder, packet)
    payload = json.loads(gzip.decompress(packet.read_bytes()))
    printed = payload['binding']
    tracks = printed['tracks']
    if (payload['song'] != stage.song or printed.get(KEY) != stage.project['instrumental_arrangement_v2'][KEY]
            or printed['prepared_sha256'] != stage.meta['performance_sha256']
            or printed['route_sha256'] != stage.meta['route_sha256']
            or tracks.keys() != {k for k in stage.paths if k.endswith('_audio')}):
        raise ValueError('钢琴快照与本次实印不一致')
    release = piano/'release'/stage.song
    for role, track in tracks.items():
        if track['name'] != stage.paths[role].name:
            raise ValueError('四轨文件名与实印登记不一致')
        copy_checked(stage.paths[role], release/track['name'], track['sha256'])
    env = dict(os.environ, ROOT=str(workspace), CHROME=str(platform_runtime.PRINT_PYTHON),
               AUDIO=str(Path(os.getenv('PIANO_AUDIO_ENV') or Path.home() / '.conda/envs/piano_audio')
                         .expanduser().resolve()), PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1')
    subprocess.run([platform_runtime.MODEL_PYTHON, '-B', '-X', 'utf8', Path(__file__).resolve(),
                    '_engrave'], cwd=piano, env=env, check=True)
    out = piano/'out/piano'
    report = piano_v2_delivery.verify(out)
    if (report['song'] != stage.song or report['input_sha256'] != file_digest(packet)
            or report['arrangement_sha256'] != payload['arrangement_sha256']
            or report['audio']['frames'] != printed['frames'] or not report['audio'].get('master_replayed')):
        raise ValueError('钢琴母带回放或编配快照与实印不一致')
    validate_mp3_cbr_stream(out/'钢琴弹唱谱.mp3', 320)
    return report


def products(stage, piano, report):
    from score_follow_clock import audit
    from score_follow_schema import song_id
    from score_follow_sources import Source

    out = piano/'out/piano'
    paths = dict(stage.paths)
    paths['original_audio'] = paths.pop('mix_audio')
    paths.update({role: out/('钢琴弹唱谱'+ext) for role, ext in PIANO_ROLES.items()})
    scores = {ext: out/('钢琴弹唱谱'+ext) for ext in SCORES}
    hashes = {i['role']: i['sha256'] for i in stage.meta['files'] if i.get('role')}
    hashes['original_audio'] = hashes.pop('mix_audio')
    for key, ext in {**PIANO_ROLES, **{s:s for s in SCORES}}.items():
        hashes[key] = report['files'][ext]['sha256']
    pages = dict(guitar_pdf=stage.meta['guitar']['pages'], vocal_pdf=stage.meta['vocal']['pages'],
                 piano_pdf=report['pages'])
    for role, path in {**paths, **scores}.items():
        if file_digest(path) != hashes[role]:
            raise ValueError('验收后文件变化 ' + role)
    files = {}
    for role in V3_SUFFIXES:
        relative = f'乐谱/{stage.song}/{delivery_filename(stage.song, role)}'
        files[role] = dict(role=role, song=stage.song, path=relative, sha256=hashes[role])
        if role in pages:
            files[role]['pages'] = pages[role]
    clock, timing = audit(stage.project, stage.plan['actual_measure_timeline'], paths, full_recording=True)
    source = Source(stage.song, song_id(stage.song), 'release_v33', files, paths, stage.score,
                    stage.folder/'prepared', stage.project, stage.plan, clock, timing)
    return source, scores, hashes, pages


def new_entry_html(text):
    # The shared writer percent-encodes the library directory too. Keep the
    # literal directory in new pages, leaving each quoted song and filename intact.
    return text.replace('"../../' + quote('乐谱') + '/', '"../../乐谱/')


def _ensure_pdf_packages():
    """Linux 上仅在模型环境缺包时补用同版本打印环境，保留原有包的优先级。"""
    if not sys.platform.startswith('linux'):
        return
    try:
        import_module('pypdfium2')
    except ModuleNotFoundError as exc:
        if exc.name != 'pypdfium2':
            raise
        version = f'python{sys.version_info.major}.{sys.version_info.minor}'
        packages = platform_runtime.PRINT_PYTHON.parents[1]/'lib'/version/'site-packages'
        if not packages.is_dir() or str(packages) in sys.path:
            raise
        sys.path.append(str(packages))
        import_module('pypdfium2')


def build_follow(work, stage, source):
    _ensure_pdf_packages()
    import score_follow_build as player
    import score_follow_render

    folder = work/'follow'/source.song_id
    for part in ('guitar', 'vocal', 'piano'):
        replay = work/'replay'/part
        replay.mkdir(parents=True)
        pdf = part+'_pdf'
        copy_checked(source.paths[pdf], replay/(part+'.pdf'), source.files[pdf]['sha256'])
        name = f'follow_{part}.json'
        if part == 'piano':
            data = work/'piano/out/piano'/name
            digest = file_digest(data)
        else:
            data = checked_member(stage.folder, name)
            digest = stage.meta['follow_hashes'][name]
        copy_checked(data, replay/name, digest)
        # export_part runs compare and verify, including lossless 240 DPI readback.
        score_follow_render.export_part(source, part, folder/part, replay, exact=True)
    player.write_song(folder, player.song_metadata(source))
    entry = folder/'试听.html'
    entry.write_bytes(new_entry_html(entry.read_text('utf8')).encode())
    expected = {role: f'../../乐谱/{quote(stage.song)}/{quote(delivery_filename(stage.song, role))}'
                for role in V3_SUFFIXES}
    if player._entry_data(entry)['urls'] != expected:
        raise ValueError('离线试听页十件套相对路径错误')
    return folder.parent


def portable_proof(proof):
    """Also relativize dictionary keys in source_hashes and reference_images."""
    def clean(value):
        if isinstance(value, list):
            return [clean(x) for x in value]
        if isinstance(value, dict):
            result = {clean(k): clean(v) for k, v in value.items()}
            if len(result) != len(value):
                raise ValueError('印刷验收记录相对化后出现重名')
            return result
        if isinstance(value, str):
            path = value.replace('\\', '/')
            if path.startswith('/') or re.match('^[A-Za-z]:/', path):
                parts = PurePosixPath(path).parts
                if '..' in parts:
                    raise ValueError('印刷验收记录路径越界')
                if 'prepared_guitar' in parts:
                    return '/'.join(('prepared', *parts[parts.index('prepared_guitar')+1:]))
                if 'guitar' in parts:
                    return '/'.join(('prepared', *parts[parts.index('guitar'):]))
                return 'prepared/' + parts[-1]
        return value
    return clean(proof)


def build_release(stage, piano, hashes, folder):
    packet = piano/'piano.json.gz'
    data = json.loads(gzip.decompress(packet.read_bytes()))
    printed = data['binding']
    folder.mkdir()
    copy_checked(packet, folder/'piano.json.gz', file_digest(packet))
    for prefix, src in [('score', stage.score), ('prepared', stage.folder/'prepared')]:
        for name in ('project.json', 'guitar/repeat_plan.json'):
            path = checked_member(src, name)
            copy_checked(path, folder/prefix/name, file_digest(path))
    proof = portable_proof(read(checked_member(stage.folder, 'prepared/verification.json')))
    boundary = checked_member(stage.folder, 'prepared/实印边界.json')
    if (read(boundary).get('passed') is not True or proof.get('passed') is not True
            or proof['pages'] != stage.meta['guitar']['pages']):
        raise ValueError('吉他实印验收或边界记录错误')
    copy_checked(boundary, folder/'prepared/实印边界.json', file_digest(boundary))
    save(folder/'prepared/verification.json', proof)
    # A fresh task may have no saved layout. Capture the actual row partition.
    breaks = dict(project_sha256=printed['prepared_sha256'], route_sha256=printed['route_sha256'],
                  measures=[r['source_measures'] for r in proof['layout_rows']],
                  paper_width_mm=proof['paper_width_mm'])
    save(folder/'score/guitar/printed_system_breaks.json', breaks)
    report = stage.project['instrumental_arrangement_v2']
    replay = stage.project['arrangements']['guitar']['instrumental_voice_replay']
    binding = dict(song=stage.song, voice_policy_version=voice_for(report[KEY]), accompaniment_policy_version=report[KEY],
                   printed=printed, outputs=hashes, seed=replay['sha256'], evidence=report['evidence_digest'],
                   protocol=replay['performance_protocol']['digest'], arrangement=report['digest'],
                   piano=data['arrangement_sha256'],
                   contents={name:file_digest(folder/name) for name in sorted(BINDING_FILES)})
    save(folder/'binding.json', binding)
    validate_release_bundle(folder, stage.song, hashes)
    return folder, stage.target


def verify_source(workspace, published, song):
    from score_follow_sources import iter_sources
    source, = iter_sources(songs=[song], published_root=published, source_root=workspace)
    if source.mode != 'release_v33' or not source.timing['full_recording']:
        raise ValueError(song + ' 未读到本次实印绑定')


def commit_song(workspace, stage, source, scores, hashes, pages, follow, binding, *, promote_candidate=False):
    from rebuild_cbr_audio_library import verify_only
    published = workspace/'主机回传'
    previous_digest = file_digest(published/SNAPSHOT)
    args = workspace, stage.song, source.paths, scores, hashes, pages, previous_digest
    options = dict(follow_stage=follow, binding_stage=binding)
    if promote_candidate:
        options['promote_candidate'] = True
    preview = publish_new_v3(*args, dry_run=True, **options)

    def readback():
        # Keep all backups and the delivery lock until both readers succeed.
        raw = json.dumps(preview, ensure_ascii=False).encode()
        if any((published/name).read_bytes() != raw for name in (SNAPSHOT, '全部乐谱.download.json', 'manifest.json')):
            raise ValueError('提交清单与预演不一致')
        for path, field in ((workspace/'全部乐谱.html', 'html'), (published/'全部乐谱.html', 'library_html'),
                            (published/'查阅.html', 'history_html')):
            if path.read_bytes() != preview[field].encode():
                raise ValueError('提交页面与预演不一致 ' + str(path))
        verify_source(workspace, published, stage.song)
        verify_only(published)

    return publish_new_v3(*args, dry_run=False, verify=readback, **options)


def publish_new_song(workspace, request):
    from piano_v2_source import ACTIVE, AUDIT
    workspace = Path(workspace).resolve()
    parent = checked_member(workspace, '临时文件/新曲发布')
    parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=parent, prefix=datetime.now().strftime('%Y%m%d_%H%M%S_')) as temp:
        work = Path(temp)
        piano = work/'piano'
        prepare_schemas(workspace, piano)
        for path in (AUDIT, ACTIVE, Path('maintained/Piano_Stage4_全库审计.json')):
            if not (workspace/path).is_file():
                raise FileNotFoundError(f'发布回读需要历史审计文件 {path}')
        prior = read(checked_member(workspace, '主机回传/'+SNAPSHOT))
        validate_snapshot(prior)
        if (prior['version'] != 3 or prior.get('follow', {}).get('version') != 1
                or prior.get('guitar_audio_revisions', {}).get('version') != 2):
            raise ValueError('请从带四轨修订账本和跟谱的第三版曲库追加')
        print('1/4 暂存吉他、人声和四轨音频', flush=True)
        stage_parent = work/'stage_parent'
        # Keep status and failure logs accessible after the private build tree is removed.
        requests = checked_member(workspace, '临时文件/服务器任务')
        if request.get('action')=='rearrange':
            require_refreshable(prior,Path(request['task_path']).resolve().parent.parent.name)
        staged_request = stage_request(request, stage_parent)
        result = run_worker(workspace, staged_request, requests)
        stage = load_stage(workspace, stage_parent, result, expected_policy=staged_request[KEY])
        print('2/4 编配三行钢琴，检查排印、母带和休止后起音', flush=True)
        report = build_piano(workspace, stage, piano)
        print('3/4 核对五轨时钟，逐页生成并校验离线跟谱', flush=True)
        source, scores, hashes, pages = products(stage, piano, report)
        follow = build_follow(work, stage, source)
        print('4/4 生成工程绑定，预演、提交并回读正式库', flush=True)
        binding = build_release(stage, piano, hashes, work/'release_v33')
        snapshot = commit_song(workspace, stage, source, scores, hashes, pages, follow, binding, promote_candidate=True)
    print(f"已发布 {stage.song}，全部乐谱共 {snapshot['songs']} 首", flush=True)
    return snapshot


def manifest_hashes(published, song, digest):
    from piano_v2_source import manifest_path
    if song != delivery_label(song):
        raise ValueError('曲名无效')
    path = manifest_path(published)
    if file_digest(path) != digest:
        raise ValueError('两端清单版本不同，请先运行接收乐谱.ps1')
    snapshot = read(path)
    validate_snapshot(snapshot)
    if (snapshot['version'] != 3 or song in snapshot['guitar_audio_revisions']['songs']
            or not any(r['song'] == song for r in snapshot['follow']['songs'])):
        raise ValueError('仅可接收清单中带跟谱的新增曲目')
    hashes = {}
    for item in snapshot['files']:
        if item['song'] == song:
            path = checked_member(published, item['path'])
            if file_digest(path) != item['sha256']:
                raise ValueError('本次十件套与清单不符 ' + str(path))
            hashes[item['role']] = item['sha256']
    if hashes.keys() != V3_SUFFIXES.keys():
        raise ValueError('清单缺少该曲十件套')
    return hashes


def archives(workspace, song):
    return {ext: checked_member(workspace, f'钢琴工程归档/{song}/{song}_钢琴弹唱谱{ext}') for ext in SCORES}


def send_bundle(workspace, song, digest, stream):
    """SSH stdout carries only a fixed set of files, under the publisher's lock."""
    published = checked_member(workspace, '主机回传')
    with delivery_lock(published):
        hashes = manifest_hashes(published, song, digest)
        scores = archives(workspace, song)
        hashes.update({ext:file_digest(path) for ext, path in scores.items()})
        folder = checked_member(workspace, '可编辑工程/'+song)
        matches = []
        for path in folder.glob('*/release_v33/binding.json'):
            base = release_target(workspace, song, path.parent)
            binding = read(checked_member(base, 'binding.json'))
            if binding.get('song') == song and binding.get('outputs') == hashes:
                matches.append(base)
        if len(matches) != 1:
            raise ValueError('远端缺少唯一匹配新曲的发布绑定')
        base, = matches
        validate_release_bundle(base, song, hashes)
        with ZipFile(stream, 'w') as bundle:
            bundle.writestr('task_id.txt', base.parent.name.encode())
            for name in sorted(BINDING_FILES | {'binding.json'}):
                bundle.write(checked_member(base, name), 'release_v33/'+name)
            for ext, path in scores.items():
                bundle.write(path, 'piano'+ext)


def install_bundle(workspace, song, digest, archive):
    """Install the same managed bundle on the client after the ten products have been received."""
    from publish_local_right_hand import catalogue_lock
    from piano_v2_source import RECEIVED

    published = checked_member(workspace, RECEIVED.as_posix())
    checked_member(published, '.接收.lock')
    members = [*sorted(BINDING_FILES), 'binding.json']
    with catalogue_lock(published), TemporaryDirectory(dir=workspace, prefix='.接收工程-') as tmp:
        stage = Path(tmp)
        hashes = manifest_hashes(published, song, digest)
        scores = archives(workspace, song)
        paths = {'piano'+ext: path for ext, path in scores.items()}
        with ZipFile(archive) as bundle:
            names = {'task_id.txt', *paths, *('release_v33/'+n for n in members)}
            if (len(bundle.infolist()) != len(names) or set(bundle.namelist()) != names
                    or any(f.compress_type != 0 or f.is_dir() for f in bundle.infolist())
                    or bundle.getinfo('task_id.txt').file_size > 255):
                raise ValueError('工程包中有重复、缺漏或未登记文件')
            task_id = bundle.read('task_id.txt').decode()
            if not re.fullmatch(r'[\w-][\w.-]*', task_id):
                raise ValueError('无效的远端任务编号')
            target = release_target(workspace, song, workspace/'可编辑工程'/song/task_id/'release_v33')
            paths.update({'release_v33/'+n:target/n for n in members})
            for name in paths:
                path = stage/name
                path.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(name) as src, path.open('xb') as out:
                    shutil.copyfileobj(src, out)
        hashes.update({ext:file_digest(stage/('piano'+ext)) for ext in scores})
        validate_release_bundle(stage/'release_v33', song, hashes)
        from piano_v2_source import manifest_path
        previous = installed_release(workspace,song)
        # 下载清单已有十件套时，本机仍可能尚未接收工程。已有的不同版本钢琴归档在下方单独拦截。
        require_refreshable(read(manifest_path(published)), song,
                            first_install=previous is None and not target.exists())
        if target.exists() and target != previous:
            raise ValueError('本机已有未绑定工程，停止接收')
        changes = []
        for ext,path in scores.items():
            if path.exists() and not path.is_file():
                raise ValueError('钢琴归档路径冲突')
            if path.exists() and file_digest(path)==hashes[ext]:
                continue
            if path.exists() and not previous:
                raise ValueError('本机已有不同版本的未绑定归档')
            changes.append((stage/('piano'+ext),path))
        if target != previous or file_digest(target/'binding.json') != file_digest(stage/'release_v33/binding.json'):
            changes.append((stage/'release_v33',target))
        if previous and previous != target:
            changes.append((None,previous))

        def readback():
            for ext, path in scores.items():
                if file_digest(path) != hashes[ext]:
                    raise ValueError('钢琴归档回读失败 ' + str(path))
            validate_release_bundle(target, song, hashes)
            verify_source(workspace, published, song)

        replace_files(stage, changes, verify=readback)
    return target


def pull_bundle(workspace, server, remote_root, song):
    from piano_v2_source import RECEIVED, manifest_path
    workspace = Path(workspace).resolve()
    if (not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9@._-]*', server) or not remote_root
            or remote_root.startswith('-') or re.search(r'[\x00-\x1f\\]', remote_root)
            or '..' in PurePosixPath(remote_root).parts):
        raise ValueError('无效的服务器别名或远端项目目录')
    published = checked_member(workspace, RECEIVED.as_posix())
    digest = file_digest(manifest_path(published))
    manifest_hashes(published, song, digest)
    command = 'cd ' + shlex.quote(remote_root) + ' && exec ' + shlex.join([
        '程序/.venv-gpu/bin/python', '-B', '-X', 'utf8', '程序/tools/publish_new_song.py',
        '_send-bundle', '--song='+song, '--manifest='+digest])
    with TemporaryDirectory(dir=workspace, prefix='.工程传输-') as tmp:
        archive = Path(tmp)/'bundle.zip'
        with archive.open('xb') as out:
            subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', server, command],
                           stdin=subprocess.DEVNULL, stdout=out, check=True)
        return install_bundle(workspace, song, digest, archive)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    pull = commands.add_parser('pull-bundle', help='运行接收乐谱.ps1 后，补收新曲绑定与钢琴归档')
    pull.add_argument('--server', required=True)
    pull.add_argument('--remote-root', required=True, help='服务器项目根目录')
    pull.add_argument('--song', required=True)
    send = commands.add_parser('_send-bundle')
    send.add_argument('--song', required=True)
    send.add_argument('--manifest', required=True)
    commands.add_parser('_engrave')
    args = parser.parse_args(argv)
    if args.command == '_engrave':
        _engrave()
    elif args.command == '_send-bundle':
        send_bundle(ROOT, args.song, args.manifest, sys.stdout.buffer)
    else:
        target = pull_bundle(ROOT, args.server, args.remote_root, args.song)
        print('钢琴归档与实印绑定已核验', target)


if __name__ == '__main__':
    main()
