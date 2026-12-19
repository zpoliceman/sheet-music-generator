"""将用户点选的格式交付到固定目录。临时打印队列不直接覆盖用户的谱。"""
from pathlib import Path
import json
import os
import re
import shutil
import tempfile
import uuid

from current_right_hand_score import catalogue_name
from guitar_pattern_configurations import editor_workspace
from publish_local_right_hand import (GUITAR_SUFFIXES, catalogue_entry, catalogue_lock, digest,
                                      publish_if_current, replace_files)


def destination(editor, program, identity):
    song = editor.projects[identity]
    label = catalogue_name(song.get('original_path',song['path']), song['title'], program.parent)
    label = re.sub(r'[^\w .（）()-]', '_', label).strip(' .')[:80] or '乐谱'
    returned = program.parent/'成品乐谱/服务器回传'
    manifest = returned/'全部乐谱.download.json'
    if os.name == 'nt' and editor.workspace == editor_workspace(program) and manifest.is_file():
        if catalogue_entry(json.loads(manifest.read_bytes()), label):
            return returned/'乐谱'/label, True
    return editor.workspace/'导出乐谱'/label, False


def deliver(editor, program, body):
    kind = body['format']
    if kind not in ('pdf', 'jpg', 'all'):
        raise ValueError('请选择 PDF、JPG 或全部保存')
    identity, job_id = body['project_id'], body['job_id']
    queue = editor.print_queue
    job = queue.get('local', job_id)
    source = editor.print_source(body)
    if (not job.get('explicit_delivery') or job['status'] != 'complete' or source != Path(job['source'])
            or digest(source) != job['source_hashes'][str(source)]):
        raise ValueError('曲谱已改变，请按当前选法重新保存')
    folder, catalogued = destination(editor, program, identity)
    folder.mkdir(parents=True, exist_ok=True)
    images = folder / '吉他谱图片'
    nonce = uuid.uuid4().hex
    stage, previous = folder/('.jpg-'+nonce), folder/('.old-'+nonce)
    result = {}
    installed = False
    try:
        if kind in ('jpg','all'):
            stage.mkdir()
            for index in range(1,job['pages']+1):
                shutil.copyfile(queue.file('local',job_id,page=index),stage/f'第{index:02}页.jpg')
            if images.exists():
                if images.is_symlink() or not images.is_dir() or any(
                    not p.is_file() or not re.fullmatch(r'第\d+页\.jpg',p.name) for p in images.iterdir()):
                    raise ValueError('吉他谱图片目录内有其他文件，请先移出')
                images.rename(previous)
            stage.rename(images)
            installed = True
            result['jpg'] = str(images)
        if kind in ('pdf','all'):
            from score_audio_delivery import deliver as deliver_audio
            printed = queue.file('local',job_id,'pdf')
            performance = Path(job['performance_project'])
            verify_performance(job, performance)
            with tempfile.TemporaryDirectory(prefix='.右手试听-', dir=folder) as temporary:
                from publish_local_right_hand import recording_policy
                options = recording_policy(folder) if catalogued else {}
                if catalogued:
                    root = folder.parents[1]
                    snapshot = json.loads((root/'全部乐谱.download.json').read_bytes())
                    matches = [r for r in snapshot['files']
                               if r['song'] == folder.name and r['role'] == 'vocals_audio']
                    if matches:
                        entry, = matches
                        vocals = (root/entry['path']).resolve()
                        if vocals.parent != folder.resolve() or digest(vocals) != entry['sha256']:
                            raise ValueError('本机单人声与清单不符')
                        frozen = Path(temporary)/'vocals.mp3'
                        shutil.copyfile(vocals, frozen)
                        if digest(frozen) != entry['sha256']:
                            raise ValueError('复制期间单人声已改变，请重新保存')
                        options['vocals_path'] = frozen
                    job = dict(job, mastering_vocals_sha256=matches[0]['sha256'] if matches else None)
                media = deliver_audio(performance, Path(temporary), folder.name, guitar_only=True, **options)
                verify_performance(job, performance)
                if digest(source) != job['source_hashes'][str(source)]:
                    raise ValueError('生成试听期间右手选法已改变，请重新保存')
                if catalogued:
                    expected = preserve_default(editor.load(identity), program, printed)
                    outputs = publish_if_current(job, printed.parent.parent, program, folder.name, media,
                                                 expected_server_pdf=expected)
                else:
                    files = {'guitar_pdf': printed, **media}
                    outputs = {role: folder / f'{folder.name}_{suffix}' for role, suffix in GUITAR_SUFFIXES.items()}
                    with catalogue_lock(folder):
                        replace_files({target: files[role] for role, target in outputs.items()})
                result.update({role.removeprefix('guitar_'): str(path) for role, path in outputs.items()})
    except BaseException:
        if installed:shutil.rmtree(images)
        if previous.exists():previous.rename(images)
        raise
    finally:
        if stage.exists():shutil.rmtree(stage)
    if previous.exists():shutil.rmtree(previous)
    return {'paths':result, 'pages':job['pages']}


def verify_performance(job, project):
    route = project.parent/'guitar/repeat_plan.json'
    route_hash = digest(route) if route.is_file() else None
    if digest(project) != job['performance_sha256'] or route_hash != job.get('performance_route_sha256'):
        raise ValueError('实印使用的演奏工程或反复路线已改变，请重新生成吉他谱')


def preserve_default(base, program, printed):
    """为后续编辑保留与正式谱对应的原始基准。"""
    published = base['project'].get('printed_default_source')
    if not published:
        return None
    from printed_guitar_baseline import default_pdf_for_record, read
    directory = base['path'].parents[1]
    default = default_pdf_for_record(program, directory, read(directory/'编辑来源.json'))
    kept = directory/'已发布默认谱.pdf'
    if not kept.is_file():
        shutil.copyfile(default, kept)
    if digest(kept) != published['pdf']:
        raise ValueError('需要先找回已验过的默认 PDF 才能覆盖查阅入口')
    versions = directory/'网页保存记录'
    versions.mkdir(exist_ok=True)
    delivered = digest(printed)
    with tempfile.NamedTemporaryFile('w', dir=versions, encoding='utf8', delete=False) as output:
        json.dump({'published': published['pdf'], 'saved': delivered}, output)
        receipt = Path(output.name)
    receipt.replace(versions/(delivered+'.json'))
    return published['pdf']
