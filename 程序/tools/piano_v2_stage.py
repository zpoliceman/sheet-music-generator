"""Pack verified performance inputs for isolated, offline engraving and listening."""
from __future__ import annotations
import argparse
import gzip
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

from piano_v2_source import AUDIT, ROOT, PianoClock, iter_song_sources


def pack(folder, selection=()):
    audit = json.loads((ROOT / 'maintained/Piano_Stage2_全库审计.json').read_bytes())
    release = json.loads((ROOT / AUDIT).read_bytes())['release']['songs']
    folder.mkdir(exist_ok=True, parents=True)
    for num, (s, ref, row) in enumerate(zip(iter_song_sources(), audit['songs'], release, strict=True), 1):
        if selection and num not in selection:
            continue
        approved = ROOT / ref['file']
        if approved.exists():
            data = approved.read_bytes()
        else:
            from piano_v2_arrange import arrange_piano_v2
            data = json.dumps(arrange_piano_v2(s).to_dict(), ensure_ascii=False, allow_nan=False,
                              separators=(',', ':')).encode()
        a = json.loads(data)
        if (sha256(data).hexdigest() != ref['sha256'] or a['binding'] != s.binding
                or s.song != row['song'] or s.song != a['song'] or s.score_end_tick != a['score_end_tick']):
            raise ValueError(f'编配与验收记录不一致 {num}')
        tracks = {k: v for k, v in row['files'].items() if k.endswith('_audio')}
        blob = _pack_source(s, a, tracks, ref['sha256'])
        path = folder / f'{num:02}.json.gz'
        path.write_bytes(blob)
        print(path.name, s.song, len(blob), sha256(blob).hexdigest(), flush=True)


def _pack_source(s, a, tracks, digest):
    from accompaniment_policy import KEY, enabled
    if a['binding'] != s.binding or enabled(s.binding) != enabled(s.instrumental_arrangement_v2):
        raise ValueError('快照伴奏策略不一致')
    snapshot = dict(song=s.song, binding=s.binding, accepted_vocal_project=s.accepted_vocal_project,
                    actual_measure_timeline=s.actual_measure_timeline, gate=s.gate, chords=s.chords,
                    sections=s.sections, pure_strum_sections=s.pure_strum_sections,
                    polyphonic_ir={'lead_voice': s.polyphonic_ir['lead_voice']},
                    instrumental_arrangement_v2={'strum_groups':s.instrumental_arrangement_v2['strum_groups']},
                    tracks=tracks, summary=s.summary(), arrangement=a, arrangement_sha256=digest)
    if enabled(s.binding):
        snapshot['instrumental_arrangement_v2'][KEY] = s.binding[KEY]
    blob = gzip.compress(json.dumps(snapshot, ensure_ascii=False, allow_nan=False,
                                    separators=(',', ':')).encode(), compresslevel=4, mtime=0)
    return blob


def pack_export(folder, path):
    from piano_v2_source import load_export_source
    from piano_v2_arrange import arrange_piano_v2
    source = load_export_source(folder)
    arrangement = arrange_piano_v2(source).to_dict()
    data = json.dumps(arrangement, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
    Path(path).write_bytes(_pack_source(source, arrangement, source.binding['tracks'], sha256(data).hexdigest()))
    return source.summary()


def unpack(path):
    payload = json.loads(gzip.decompress(Path(path).read_bytes()))
    a = SimpleNamespace(**payload.pop('arrangement'))
    s = SimpleNamespace(**payload)
    s.clock = PianoClock(s.accepted_vocal_project)
    s.clock.actual_measure_timeline = s.actual_measure_timeline
    s.audio_origin_seconds = s.clock.seconds(0)
    s.score_end_tick = s.clock.total_ticks
    from accompaniment_policy import enabled
    if enabled(s.binding) != enabled(s.instrumental_arrangement_v2):
        raise ValueError('快照伴奏策略不一致')
    if s.binding != a.binding or s.score_end_tick != a.score_end_tick or s.song != a.song:
        raise ValueError('输入版本不一致')
    return s, a


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('selection', nargs='*', type=int)
    args = parser.parse_args()
    pack(args.folder, args.selection)
