"""Build an isolated four-track batch, or audit a published CBR library read-only."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

import numpy as np
import soundfile as sf

import guitar_audio_revisions as rev
import piano_v2_source as legacy
import score_audio_delivery as audio
from rebuild_guitar_audio_library import measure
from score_export import sha256
from score_follow_build import (RUNTIME, read_parts, recompose_audio_revision, entry_metadata,
                                compose_song_html, song_metadata)
from score_follow_clock import audit
from score_follow_sources import iter_sources

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'desktop'))
from pdf_delivery import _check_installed, _check_follow_files, _safe, validate_release_bundle
from returned_catalogue import validate_snapshot


def bind_masters(source, root):
    """Rebase absolute paths in memory only. Always check the original input hash."""
    project = dict(source.project)
    shared = project['shared_analysis'] = dict(project['shared_analysis'])
    binding = shared['input_binding'] = deepcopy(shared['input_binding'])
    song = root/'可编辑工程'/source.title
    for key in ('mix', 'vocals', 'accompaniment'):
        rec = binding['sources'][key]
        path = legacy.bound_recording(root, song, source.score, rec)
        if sf.info(path).format not in ('WAV','WAVEX','FLAC','RF64'):
            raise ValueError(f'{source.title} 母带格式错误 {key}')
        rec['path'] = str(path)
    return project


def audio_checks(paths, frames):
    vocals, rate = sf.read(paths['vocals_audio'], dtype='float32', always_2d=True)
    if rate != audio.SAMPLE_RATE or vocals.shape != (frames, 2):
        raise ValueError('人声时钟错误')
    return {k:audio.validate_mp3(paths[k], frames, require_cbr=True,
                                 vocals=vocals if k == 'guitar_audio' else None)
            for k in rev.AUDIO_ROLES_V2}


def build_song(source, output, root, source_root, record, previous):
    title, full = source.title, source.timing['full_recording']
    paths = source.paths
    master = {}
    if full != (source.mode == 'release_v33'):
        raise ValueError('完整录音标志错误')
    with TemporaryDirectory(dir=output) as tmp:
        generated = audio.deliver(bind_masters(source, source_root), Path(tmp), title, guitar_only=False,
                                  source_root=source.score, print_plan=source.plan, full_recording=full,
                                  mastering_report=master)
        generated['original_audio'] = generated.pop('mix_audio')
        midi = generated.pop('guitar_midi').read_bytes()
        if midi != paths['guitar_midi'].read_bytes():
            raise ValueError(title + ' 吉他 MIDI 字节不同')
        new = {}
        for k in rev.AUDIO_ROLES_V2:
            dest = _safe(output, source.files[k]['path'])
            dest.parent.mkdir(parents=True, exist_ok=True)
            new[k] = generated[k].replace(dest)
    _, timing = audit(source.project, source.bars, {**paths, **new}, full)
    entry = _safe(root, record['entry'])
    parts = read_parts(entry.parent, {k:v['sha256'] for k,v in record['parts'].items()})
    if (timing != source.timing or any(p['clock'] != timing for p in parts.values())
            or sha256(entry) != record['entry_sha256']):
        raise ValueError(title + ' 试听页或跟谱时钟不同')
    hashes = {k:sha256(p) for k,p in new.items()}
    dest = _safe(output, record['entry'])
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(recompose_audio_revision(entry, parts, hashes))
    frames = timing['total_frames']
    old = {k:previous['old'].get(k, source.files[k]['sha256']) for k in rev.ROLES_V2}
    if any(old[k] == hashes[k] for k in hashes):
        raise ValueError(title + ' 音轨未更新')
    proof = dict(notes=previous['notes'], events_sha256=previous['events_sha256'], old=old,
                 new=dict(hashes, guitar_midi=sha256(paths['guitar_midi'])),
                 entry_sha256=sha256(dest), frames=frames)
    notes = audio.expanded_notes(source.project, print_plan=source.plan)
    guitar = source.project['arrangements']['guitar']
    intervals = guitar.get('instrumental_arrangement_v2', {}).get('rest_intervals', guitar.get('rest_intervals', ()))
    rests = list(audio.rest_ranges(source.clock, intervals, frames))
    _, velocities = rev.events(midi)

    def metrics(tracks):
        voice, _ = sf.read(tracks['vocals_audio'], always_2d=True, dtype='float32')
        result = measure(tracks['guitar_audio'], velocities, notes, source.clock, rests, voice)
        result['peaks'] = {k:float(np.abs(sf.read(tracks[k], dtype='float32')[0]).max())
                           for k in rev.AUDIO_ROLES_V2}
        return result

    stats = dict(mode=source.mode, frames=frames, rests=len(rests), **master,
                 old=metrics(paths), new=metrics(new),
                 cbr={k:audio.validate_mp3_cbr_stream(p) for k,p in new.items()})
    if master['pcm_rest_peak'] not in (None, 0.) or stats['new']['mix_peak'] >= 1:
        raise ValueError(title + ' 休止区或叠播异常')
    return proof, stats


def build(output, songs=None, *, published_root=None, audit_root=None, source_root=None):
    root = Path(published_root or legacy.ROOT/legacy.RECEIVED).resolve()
    output = Path(output).resolve()
    source_root = Path(source_root or legacy.ROOT).resolve()
    if output.is_relative_to(root) or output.is_relative_to((legacy.ROOT/legacy.RECEIVED).resolve()):
        raise ValueError('输出不能位于正式库内')
    manifest = legacy.manifest_path(root)
    if sha256(manifest) != rev.PREVIOUS:
        raise ValueError('正式清单已换版')
    snapshot = json.loads(manifest.read_bytes())
    records = {r['song']:r for r in snapshot['follow']['songs']}
    prior = snapshot['guitar_audio_revisions']['songs']
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError('需要空的隔离目录')
    rows, reports = {}, {}
    for s in iter_sources(songs=songs, published_root=root, audit_root=audit_root, source_root=source_root):
        print(s.title, s.mode, flush=True)
        rows[s.title], reports[s.title] = build_song(s, output, root, source_root, records[s.title], prior[s.title])
    if not rows or sha256(manifest) != rev.PREVIOUS:
        raise ValueError('批次为空或清单换版')
    runtime = output/'跟谱/runtime'
    runtime.mkdir(parents=True)
    for name in ('player.js', 'player.css'):
        shutil.copyfile(RUNTIME/name, runtime/name)
    ledger = rev.seal_v2(rev.PREVIOUS, rows)
    if songs is None or len(rows) == 24:
        target = deepcopy(snapshot['files'])
        for f in target:
            if f['role'] in rev.AUDIO_ROLES_V2:
                f['sha256'] = rows[f['song']]['new'][f['role']]
        rev.verify(ledger, target, output, fallback_root=root)
    for name, value in [('metrics.json', reports), (rev.LEDGER, ledger)]:
        (output/name).write_bytes(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2).encode())


def _verify_addition(source, root, record, workspace):
    from publish_new_song import new_entry_html
    from score_follow_schema import validate

    title = source.title
    if source.mode != 'release_v33' or not source.timing['full_recording']:
        raise ValueError(title + ' 缺少完整录音的独立发布绑定')
    entry = _safe(root, record['entry'])
    parts = read_parts(entry.parent, {k:v['sha256'] for k,v in record['parts'].items()})
    for part in parts.values():
        validate(part, source)
    expected = new_entry_html(compose_song_html(song_metadata(source), parts)).encode()
    if sha256(entry) != record['entry_sha256'] or entry.read_bytes() != expected:
        raise ValueError(title + ' 新曲试听页与十件套或跟谱数据不符')
    audio_checks(source.paths, source.timing['total_frames'])
    audio.validate_mp3_cbr_stream(source.paths['piano_audio'], 320)
    hashes = {role: item['sha256'] for role, item in source.files.items()}
    for ext in ('.musicxml', '.mxl'):
        hashes[ext] = sha256(_safe(workspace, f'钢琴工程归档/{title}/{title}_钢琴弹唱谱{ext}'))
    validate_release_bundle(source.prepared.parent, title, hashes)


def verify_only(root, *, audit_root=None, source_root=None):
    root = Path(root).resolve()
    manifest = legacy.manifest_path(root)
    raw = manifest.read_bytes()
    snapshot = json.loads(raw)
    validate_snapshot(snapshot)
    ledger = snapshot['guitar_audio_revisions']
    if (snapshot['version'] != 3 or snapshot['songs'] < 24 or ledger['version'] != 2
            or snapshot.get('follow', {}).get('version') != 1):
        raise ValueError('需要完整的 v2 四轨修订')
    rows = rev.verify(ledger, snapshot['files'], root)
    _check_installed(root, snapshot)
    for item in snapshot['follow']['runtime']:
        if item['sha256'] != sha256(RUNTIME/Path(item['path']).name):
            raise ValueError('播放器版本不一致')
    records = {r['song']: r for r in snapshot['follow']['songs']}
    extra_songs = records.keys() - rows.keys()
    if extra_songs:
        # The server and the Windows receiver store the same library at different depths.
        if source_root is None:
            source_root = (root.parents[1] if root.parts[-2:] == legacy.RECEIVED.parts
                           else root.parent if root.name == '主机回传' else legacy.ROOT)
        workspace = Path(source_root).resolve()
        remaining = extra_songs.copy()
        for source in iter_sources(songs=extra_songs, published_root=root,
                                   audit_root=audit_root, source_root=workspace):
            remaining.remove(source.title)
            _verify_addition(source, root, records[source.title], workspace)
        if remaining:
            raise ValueError('新曲工程未完整核验 ' + str(sorted(remaining)))
    for title, row in rows.items():
        record = records[title]
        paths = {i['role']:_safe(root,i['path']) for i in snapshot['files'] if i['song'] == title}
        entry = _safe(root, record['entry'])
        parts = read_parts(entry.parent)
        hashes = {k:row['new'][k] for k in rev.AUDIO_ROLES_V2}
        _check_follow_files(entry_metadata(entry)['files'], title, paths)
        if (row['entry_sha256'] != sha256(entry) or entry.read_bytes() != recompose_audio_revision(entry, parts, hashes)
                or any(p['clock']['total_frames'] != row['frames'] for p in parts.values())):
            raise ValueError(title + ' 跟谱页或帧数不符')
        audio_checks(paths, row['frames'])
    if manifest.read_bytes() != raw:
        raise ValueError('核对期间清单换版')
    print(f"通过 {snapshot['songs']} 首、{4 * snapshot['songs']} 条恒定码率音轨及跟谱校验")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--published-root', type=Path, default=legacy.ROOT/legacy.RECEIVED)
    parser.add_argument('--audit-root', type=Path)
    parser.add_argument('--source-root', type=Path)
    parser.add_argument('--songs', nargs='+')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--verify-only', action='store_true')
    mode.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.verify_only:
        if args.songs:
            parser.error('--verify-only 检查全库')
        verify_only(args.published_root, audit_root=args.audit_root, source_root=args.source_root)
    else:
        build(args.output, args.songs, published_root=args.published_root,
              audit_root=args.audit_root, source_root=args.source_root)
