"""保留原编配的第一遍和弦、指型和实弹音，作为整个长反复的共同伴奏。"""
from collections import Counter
from itertools import groupby

from guitar_stage_grips import choose
from reviewed_guitar_picking import verified_reviews


def original_grip(diagram):
    return dict(name=diagram['shape_name'], root=diagram['root_pc'], quality=diagram['quality'],
                bass=diagram['bass_pc'], capo=diagram['capo'], barre=diagram.get('barre'),
                frets=diagram['frets'], **{k:diagram[k] for k in ('fingers','finger_count') if k in diagram})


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
    if project.get('harmony_v2'):
        from approved_guitar_grips import approved_fingering, require_printed

        result = []
        for i, (bar, (notes, _, _)) in enumerate(zip(bars, materials)):
            measure = project['harmony_v2']['measures'][i]
            if (bar['start_tick'], bar['end_tick']) != (measure['start_tick'], measure['end_tick']):
                raise ValueError('和声小节与演奏表的起止时刻不一致')
            events = []
            for event in measure['events']:
                held = {int(s): f for s, f in event['frets'].items()}
                row = require_printed(event['shape_name'], [(s, held.get(s, -1)) for s in range(6, 0, -1)], bar['start_tick'] + event['at'])
                grip = original_grip({**event, **approved_fingering(row)})
                grip['low'] = max(held)
                events.append(dict(at=event['at'], end_at=event['end_at'], grip=grip))
            played = [performed(r) for r in sorted(note_row(n, bar['start_tick']) for n in notes)]
            result.append(dict(notes=played, grips=events, editable=i in editable))
        return result
    measures = []
    for idx, (bar, (notes, chords, observations)) in enumerate(zip(bars, materials)):
        start, end = bar['start_tick'], bar['end_tick']
        charts = [d for d in diagrams if d['start_tick'] < end and start < d['end_tick']]
        events = []
        def append_grip(a, z, grip):
            if events and events[-1]['grip'] == grip and events[-1]['end_at'] >= a:
                events[-1]['end_at'] = max(events[-1]['end_at'], z)
            else:
                events.append(dict(at=a, end_at=z, grip=grip))
        for d in sorted(charts, key=lambda d:d['start_tick']):
            grip = original_grip(d)
            append_grip(max(start,d['start_tick'])-start,min(end,d['end_tick'])-start,grip)
        if not charts:
            for chord in chords:
                if chord['name']=='N.C.':
                    continue
                a, z = max(start,chord['start_tick']), min(end,chord['end_tick'])
                pitches = Counter(n['pitch_midi']%12 for n in notes if a<=n['start_tick']<z)
                ws = [w for w in observations if w['start_tick']<z and w['end_tick']>a]
                grip = choose([chord],ws,capos[idx],pitches,True,False)
                if grip:
                    append_grip(a-start,z-start,grip)
        measures.append(dict(notes=[performed(r) for r in sorted(note_row(n,start) for n in notes)],
                             grips=events,editable=idx in editable))
    return measures


def _bar_harmony_signature(measure):
    # Label-only editions predate structured chord identities.
    return tuple((entry['at'], g['root'], g['quality'], g['bass'])
                 for entry in measure.get('grips', []) if isinstance(g := entry['grip'], dict))


def apply_first_pass(measures, bars, groups, material=None, printed_keys=None):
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
        if material is not None:
            return index not in crossing
        limit = 480 / bars[index]['meter'][1]
        return all(overhang <= limit for _, _, overhang in crossing.get(index, ()))

    printable = []
    release_edges = set()
    # A voicing chosen to clear a sustained string at one visit must also survive printing.
    def voicings(measure):
        return tuple((g.get('capo'), tuple(sorted(g.get('frets', {}).items())))
                     for entry in measure.get('grips', []) if isinstance(g := entry['grip'], dict))
    signatures = printed_keys if printed_keys is not None else [
        (tuple(b['meter']), b['end_tick']-b['start_tick'], bool(b.get('pickup')),
         _bar_harmony_signature(m), voicings(m)) for m,b in zip(measures,bars)]
    for group in groups:
        starts = group['starts']
        if len(starts)<2 or starts!=sorted(set(starts)) or starts[0]<0 or starts[-1]+group['length']>len(bars) or any(
                b-a < group['length'] for a,b in zip(starts,starts[1:])):
            continue
        def same_harmony(offset):
            ids = [s+offset for s in starts]
            for key in ('actions', 'techniques'):
                if any(measures[i].get(key,[]) != measures[ids[0]].get(key,[]) for i in ids[1:]):
                    return False
            if material and any(material[i].protected or not material[i].vocal_picking for i in ids):
                if len({material[i].notes for i in ids}) != 1:
                    return False
            return len({signatures[i] for i in ids}) == 1
        for matches, offsets in groupby(range(group['length']), key=same_harmony):
            if not matches:
                continue
            run = list(offsets)
            lo, hi = run[0], run[-1] + 1
            while lo < hi and not all(safe_edge(start+lo) for start in starts):
                lo += 1
            while lo < hi and not all(safe_edge(start+hi) for start in starts):
                hi -= 1
            floor = 6 if group.get('complete_phrase') else 8
            if any(sum(not b.get('pickup') for b in bars[s+lo:s+hi]) < floor for s in starts):
                continue
            printable.append({**group, 'starts':[s+lo for s in starts], 'length':hi-lo})
    # Discovery and the previous edition may nominate overlapping sections.
    occupied = set()
    selected = []
    for g in sorted(printable,key=lambda g: -g['length']*(len(g['starts'])-1)):
        visits = {s+i for s in g['starts'] for i in range(g['length'])}
        if not occupied.isdisjoint(visits):
            continue
        selected.append(g)
        occupied.update(visits)
        release_edges.update(s+i for s in g['starts'] for i in (0,g['length']))
    printable = sorted(selected,key=lambda g:g['starts'][0])
    releases = []
    for edge in sorted(release_edges):
        for i,note,_ in crossing.get(edge, ()):
            duration = bars[edge]['start_tick'] - bars[i]['start_tick'] - note['at']
            if duration < note['length']:
                releases.append(dict(measure=i+1, at=note['at'], string=note['string'],
                                     shortened_ticks=note['length']-duration))
                note['length'] = duration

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
