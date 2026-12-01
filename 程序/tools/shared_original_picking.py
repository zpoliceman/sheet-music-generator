"""保留原编配的第一遍和弦、指型和实弹音，作为整个长反复的共同伴奏。"""
from collections import Counter

from guitar_stage_grips import choose
from reviewed_guitar_picking import verified_reviews


def original_grip(diagram):
    return dict(name=diagram['shape_name'], root=diagram['root_pc'], quality=diagram['quality'],
                bass=diagram['bass_pc'], capo=diagram['capo'], barre=diagram.get('barre'),
                frets=diagram['frets'])


def note_row(note, origin):
    return [note['start_tick']-origin, note['end_tick']-origin, note['string'], note['fret'],
            note['pitch_midi'], note.get('velocity', 80)]


def performed(row):
    at, end, string, fret, pitch, velocity = row
    return dict(at=at, length=end-at, string=string, fret=fret, pitch=pitch, velocity=velocity)


def original_measures(project, bars, materials, capos, editable):
    guitar = project['arrangements']['guitar']
    diagrams = guitar.get('fingering_diagrams', [])
    verified_reviews(project)
    measures = []
    for idx, (bar, (notes, chords, observations)) in enumerate(zip(bars, materials)):
        start, end = bar['start_tick'], bar['end_tick']
        charts = [d for d in diagrams if d['start_tick'] < end and start < d['end_tick']]
        events = []
        for d in sorted(charts, key=lambda d:d['start_tick']):
            grip = original_grip(d)
            if not events or grip != events[-1]['grip']:
                events.append(dict(at=max(0,d['start_tick']-start), grip=grip))
        if not charts:
            for chord in chords:
                if chord['name']=='N.C.':
                    continue
                a, z = max(start,chord['start_tick']), min(end,chord['end_tick'])
                pitches = Counter(n['pitch_midi']%12 for n in notes if a<=n['start_tick']<z)
                ws = [w for w in observations if w['start_tick']<z and w['end_tick']>a]
                grip = choose([chord],ws,capos[idx],pitches,True,False)
                if grip and (not events or grip != events[-1]['grip']):
                    events.append(dict(at=a-start,grip=grip))
        measures.append(dict(notes=[performed(r) for r in sorted(note_row(n,start) for n in notes)],
                             grips=events,editable=idx in editable))
    return measures


def apply_first_pass(measures, bars, groups):
    """乐段的每一遍都演奏第一遍的原谱。小节线上的短延音先收住，长延音留在反复之外。"""
    from copy import deepcopy

    crossing = {}
    for index, measure in enumerate(measures):
        base = bars[index]['start_tick']
        for note in measure['notes']:
            end = base + note['at'] + note['length']
            following = index + 1
            while following < len(bars) and bars[following]['start_tick'] < end:
                edge = bars[following]['start_tick']
                crossing.setdefault(following, []).append((index, note, end-edge))
                following += 1

    def safe_edge(index):
        # 至多收短四分之一拍，避免把过门的长音截在中间。
        if index == len(bars):
            return True
        limit = 480 / bars[index]['meter'][1]
        return all(overhang <= limit for _, _, overhang in crossing.get(index, ()))

    printable = []
    release_edges = set()
    for group in groups:
        starts = group['starts']
        lo, hi = 0, group['length']
        while lo < hi and not all(safe_edge(start+lo) for start in starts):
            lo += 1
        while lo < hi and not all(safe_edge(start+hi) for start in starts):
            hi -= 1
        if any(sum(not b.get('pickup') for b in bars[s+lo:s+hi]) < 8 for s in starts):
            continue
        printable.append({**group, 'starts':[s+lo for s in starts], 'length':hi-lo})
        release_edges.update(s+offset for s in starts for offset in (lo,hi))
    releases = []
    for edge in sorted(release_edges):
        for i,note,overhang in crossing.get(edge, ()):
            note['length'] -= overhang
            releases.append(dict(measure=i+1, at=note['at'], string=note['string'], shortened_ticks=overhang))

    changes = []
    for group in printable:
        first, *others = group['starts']
        for offset in range(group['length']):
            source = first+offset
            for start in others:
                target = start+offset
                if measures[target] != measures[source]:
                    changes.append(dict(measure=target+1, from_measure=source+1))
                measures[target] = deepcopy(measures[source])
    return printable, changes, releases
