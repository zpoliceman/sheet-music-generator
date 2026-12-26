"""Read only the songs selected by the published manifest."""
from dataclasses import dataclass
import gzip
import json
from pathlib import Path

import piano_v2_source as legacy
from score_follow_clock import audit, SongClock
from score_follow_schema import song_id


@dataclass
class Source:
    title: str
    song_id: str
    mode: str
    files: dict
    paths: dict
    score: Path
    prepared: Path | None
    project: dict
    plan: dict
    clock: SongClock
    timing: dict

    @property
    def bars(self):
        return self.plan['actual_measure_timeline']


def guitar_legato_ticks(source):
    from accompaniment_policy import uses_v311_plan
    from guitar_performance_actions import effective_techniques

    guitar = getattr(source, 'project', {}).get('arrangements', {}).get('guitar', {})
    if not uses_v311_plan(guitar.get('default_right_hand_policy_version')):
        return set()
    return {t['target_tick'] for t in effective_techniques(guitar) if t.get('right_hand_reattack') is False}


def _release(folder, title, files):
    matches = []
    for path in folder.glob('*/*/binding.json'):
        b = json.loads(path.read_bytes())
        if b.get('song') == title and all(b.get('outputs', {}).get(k) == f['sha256'] for k,f in files.items()):
            matches.append((path.parent, b))
    if len(matches) != 1:
        raise ValueError(f'{title} 缺少唯一匹配十件成品的发布绑定')
    base, binding = matches[0]
    for name, digest in binding['contents'].items():
        path = (base/name).resolve()
        if not path.is_relative_to(base.resolve()):
            raise ValueError(name)
        legacy._checked(path, digest)
    printed = binding['printed']
    if (printed['pdf_sha256'] != files['guitar_pdf']['sha256'] or
            printed['midi_sha256'] != files['guitar_midi']['sha256'] or
            'piano.json.gz' not in binding['contents']):
        raise ValueError(title)
    legacy._checked(base/'score/project.json', printed['source_sha256'])
    packet = json.loads(gzip.decompress((base/'piano.json.gz').read_bytes()))
    if (packet['song']!=title or packet['binding']!=printed or
            packet['arrangement_sha256']!=binding['piano'] or
            legacy._digest(packet['accepted_vocal_project'])!=printed['voice_sha256'] or
            legacy._digest(packet['actual_measure_timeline'])!=printed['timeline_sha256']):
        raise ValueError(f'{title} 独立钢琴工程与发布绑定不符')
    from accompaniment_policy import has_motifs, KEY, uses_precise_plan, voice_for
    if has_motifs(binding) or has_motifs(printed):
        from piano_v2_stage import unpack
        from instrumental_finalization_v2 import require_project_policy
        if (base.name != 'release_v33' or binding.get(KEY) != printed.get(KEY)
                or binding.get('voice_policy_version') != voice_for(printed[KEY])):
            raise ValueError('独立工程目录、伴奏或声部版本错误')
        precise = uses_precise_plan(printed[KEY])
        if not precise:
            unpack(base/'piano.json.gz')
        project = json.loads(legacy._checked(base/'prepared/project.json', printed['prepared_sha256']))
        ir = require_project_policy(project, printed[KEY])
        if precise:
            unpack(base/'piano.json.gz',original=project)
        replay = project['arrangements']['guitar']['instrumental_voice_replay']
        if (ir['cache_sha256'] != printed['cache_sha256']
                or replay['performance_protocol']['digest'] != binding['protocol']
                or replay['instrumental_evidence']['digest'] != printed['evidence_digest']):
            raise ValueError('跟谱来源与实印转录缓存、演奏协议或器乐证据不符')
        if precise and (printed['performance_protocol']!=replay['performance_protocol']['version']
                or printed['protocol_digest']!=binding['protocol']
                or packet['accompaniment_v38']!=replay['instrumental_evidence']['accompaniment_v38']):
            raise ValueError('跟谱钢琴快照与吉他共享计划不符')
    return base, printed


def iter_sources(root=legacy.ROOT, songs=None, *, published_root=None, audit_root=None, source_root=None):
    root = Path(root).resolve()
    received = Path(published_root or root/legacy.RECEIVED).resolve()
    audit_root = Path(audit_root or root).resolve()
    rebase = source_root is not None
    source_root = Path(source_root or root).resolve()
    manifest = json.loads(legacy.manifest_path(received).read_bytes())
    groups = {}
    for f in manifest['files']:
        group = groups.setdefault(f['song'], {})
        if f['role'] in group:
            raise ValueError(f['role'])
        group[f['role']] = f
    if len({song_id(s) for s in groups}) != manifest['songs'] or len(groups) != manifest['songs']:
        raise ValueError('曲目标识重复或曲数不符')
    if songs is not None and set(songs)-groups.keys():
        raise KeyError(set(songs)-groups.keys())
    revisions = {}
    rows, protected, installed = legacy._catalog(
        root, revisions=revisions, published_root=received, audit_root=audit_root)
    history = {r['song']: r for r in rows}
    for title, files in groups.items():
        if songs is not None and title not in songs:
            continue
        paths = {role: received/f['path'] for role,f in files.items()}
        for role, path in paths.items():
            legacy._checked(path, files[role]['sha256'])
        folder = source_root/'可编辑工程'/title
        prepared = None
        full = False
        if title in history:
            score_file, digest = legacy.protected_project(folder, protected)
            score = score_file.parent
            raw = legacy._checked(score_file, digest)
            if title in installed:
                mode = 'installed'
                item = installed[title]
                prepared = audit_root/legacy.INSTALLED/item['version']/'prepared'
                identity = json.loads((prepared.parent/'身份.json').read_bytes())
                pdf = files['guitar_pdf']['sha256']
                if ((identity['song'], identity['source'], identity['pdf']) != (title,digest,pdf)
                        or (item['source_hash'],item['pdf_hash'],item['prepared_sha256'],item['route_sha256'])
                        != (digest,pdf,history[title]['prepared'],history[title]['route'])):
                    raise ValueError(f'{title} 工程身份不符')
            else:
                mode = 'rebuilt'
                project, bars = legacy._rebuild(score_file, raw, voice_policy_version='3.1',
                                                source_root=source_root if rebase else None)
                plan = dict(actual_measure_timeline=bars)
                from score_audio_delivery import delivery_parts, validate_delivery_midi
                validate_delivery_midi(paths['guitar_midi'], *delivery_parts(project, print_plan=plan),
                                       historical=title not in revisions)
        else:
            from guitar_audio_revisions import historical
            base, item = _release(folder, title, {k:historical(v, revisions) for k,v in files.items()})
            mode, score, prepared = base.name, base/'score', base/'prepared'
            full = item.get('full_recording') is True
        if prepared:
            project = json.loads(legacy._checked(prepared/'project.json', item['prepared_sha256']))
            plan = json.loads(legacy._checked(prepared/'guitar/repeat_plan.json', item['route_sha256']))
            if plan.get('prepared_harmony_digest', project['harmony_v2']['digest']) != project['harmony_v2']['digest']:
                raise ValueError(f'{title} 路线与和声摘要不匹配')
        clock, timing = audit(project, plan['actual_measure_timeline'], paths, full)
        if title not in history and (timing['total_frames']!=item['frames'] or
                legacy._digest(project['accepted_vocal_project'])!=item['voice_sha256'] or
                legacy._digest(plan['actual_measure_timeline'])!=item['timeline_sha256']):
            raise ValueError(f'{title} 正式音轨、人声或演奏路线不符')
        yield Source(title, song_id(title), mode, files, paths, score, prepared, project, plan, clock, timing)


if __name__ == '__main__':
    for source in iter_sources():
        t = source.timing
        print(source.title, source.mode, *(t[k] for k in ('audio_origin_seconds','first_tick_seconds',
              'score_end_seconds','duration_seconds','total_frames')), *(m['max_error_ms'] for m in t['midi'].values()), flush=True)
