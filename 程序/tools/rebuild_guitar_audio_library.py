"""Build an isolated batch. Publication is a separate, explicitly invoked transaction."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

import numpy as np
import soundfile as sf

from guitar_audio_revisions import BASE, BASE_EVENTS, LEDGER, ROLES, baseline, compare, seal
from piano_v2_source import ROOT, RECEIVED
import score_audio_delivery as audio
from score_export import sha256
from score_follow_build import read_parts, recompose
from score_follow_clock import audit
from score_follow_sources import iter_sources


def role(note):
    if note.get('melody_accent'):
        return 'accent'
    if note.get('legato_in'):
        return 'legato'
    if note.get('natural_bass'):
        return 'natural_bass'
    if note.get('action_kind') in ('pinch', 'strum'):
        return note['action_kind']
    if note['section'] in audio.INSTRUMENTAL:
        return 'instrumental_' + ('melody' if note.get('role') == 'instrumental_melody'
                                  else 'bass' if note.get('role') == 'bass' else 'harmony')
    return 'bass' if note.get('role') == 'bass' else 'pluck'


def measure(path, velocities, notes, clock, rests, vocals):
    x, rate = sf.read(path, always_2d=True, dtype='float32')
    if rate != audio.SAMPLE_RATE or x.shape != vocals.shape:
        raise ValueError('解码后的人声与吉他时钟不一致')
    levels = defaultdict(list)
    for note in notes:
        i = round((clock.seconds(note['start_tick']) - clock.audio_origin_seconds)*rate)
        if 0 <= i < len(x):
            levels[role(note)].append(float(np.mean(np.square(x[i:i+rate//20]), dtype=np.float64)))
    ref = np.median(levels['accent']) if levels.get('accent') else 0
    ratios = {r: round(10*np.log10(max(1e-15, np.median(values))/ref), 2)
              for r, values in levels.items()} if ref else {}
    p10, p50, p95 = np.percentile(velocities, (10, 50, 95))
    return dict(p10=p10, p50=p50, p95=p95, spread=p95-p50, onset_db=ratios,
                lufs=audio.integrated_lufs(x), peak=float(np.abs(x).max()),
                mix_peak=float(np.abs(x + vocals).max()),
                rest_peak=max((float(np.abs(x[a:b]).max()) for a,b in rests), default=None))


def build_song(source, output, follow):
    title, full = source.title, source.timing['full_recording']
    if full != (source.mode == 'release_v33'):
        raise ValueError('独立发布的完整录音标志不符')
    paths = source.paths
    master = {}
    new = audio.deliver(source.project, output/'乐谱'/title, title, guitar_only=True,
                        vocals_path=paths['vocals_audio'], print_plan=source.plan, full_recording=full,
                        mastering_report=master)
    proof, old_v, new_v = compare(paths['guitar_midi'].read_bytes(), new['guitar_midi'].read_bytes())
    _, timing = audit(source.project, source.bars, {**paths, **new}, full)
    folder = ROOT/RECEIVED/Path(follow['entry']).parent
    parts = read_parts(folder, {k:v['sha256'] for k,v in follow['parts'].items()})
    if timing != source.timing or any(p['clock'] != timing for p in parts.values()):
        raise ValueError(title + ' 跟谱时钟不同')
    entry = folder/'试听.html'
    if sha256(entry) != follow['entry_sha256']:
        raise ValueError(title + ' 旧跟谱入口损坏')
    hashes = {k:sha256(new[k]) for k in ROLES}
    dest = output/follow['entry']
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(recompose(entry, parts, dict(hashes, guitar_pdf=source.files['guitar_pdf']['sha256'])))
    proof.update(old={k:source.files[k]['sha256'] for k in ROLES}, new=hashes,
                 entry_sha256=sha256(dest), frames=timing['total_frames'])
    notes = audio.expanded_notes(source.project, print_plan=source.plan)
    guitar = source.project['arrangements']['guitar']
    intervals = guitar.get('instrumental_arrangement_v2', {}).get('rest_intervals', guitar.get('rest_intervals', ()))
    rests = list(audio.rest_ranges(source.clock, intervals, proof['frames']))
    vocals, _ = sf.read(paths['vocals_audio'], always_2d=True, dtype='float32')
    stats = dict(mode=source.mode, notes=proof['notes'], frames=proof['frames'], rests=len(rests),
                 event_diff=0, frame_diff=0, **master,
                 old=measure(paths['guitar_audio'], old_v, notes, source.clock, rests, vocals),
                 new=measure(new['guitar_audio'], new_v, notes, source.clock, rests, vocals))
    if master['pcm_rest_peak'] not in (None, 0.) or master['pcm_peak'] > .75:
        raise ValueError(title + ' 编码前休止区或吉他峰值不符')
    if stats['new']['mix_peak'] >= 1 or stats['new']['peak'] > .92:
        raise ValueError(title + ' 解码峰值超限')
    return proof, stats


def build(output, songs=None):
    output = Path(output).resolve()
    runtime = (ROOT/'程序/HTML/runtime').resolve()
    if not output.is_relative_to(runtime) or output == runtime:
        raise ValueError('试制目录必须位于程序/HTML/runtime 下')
    manifest = ROOT/RECEIVED/'全部乐谱.download.json'
    previous = sha256(manifest)
    if previous != BASE:
        raise ValueError('当前清单与修订基准不符')
    rows = {r['song']:r for r in json.loads(manifest.read_bytes())['follow']['songs']}
    proofs, reports = {}, {}
    for s in iter_sources(songs=songs):
        print(s.title, s.mode, flush=True)
        proofs[s.title], reports[s.title] = build_song(s, output, rows[s.title])
        print(reports[s.title]['new'], flush=True)
    if not reports or sha256(manifest) != previous:
        raise ValueError('试制为空或清单已换版')
    if songs is None or len(proofs) == 24:
        if (Counter(r['mode'] for r in reports.values()) != {'installed':20, 'rebuilt':3, 'release_v33':1}
                or sum(r['notes'] for r in reports.values()) != 32660 or baseline(proofs) != BASE_EVENTS):
            raise ValueError('全库工程来源或音符总数不符')
    for name, data in [(LEDGER, seal(previous, proofs)), ('metrics.json', reports)]:
        (output/name).write_bytes(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False).encode())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--songs', nargs='+')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    build(args.output, args.songs)
