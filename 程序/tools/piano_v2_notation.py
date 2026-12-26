"""Build the written performance on the original, variable-length measure grid."""
from __future__ import annotations
from bisect import bisect_right
from collections import defaultdict
from itertools import groupby
import re

from piano_v2_audio import sections

LABELS = dict(intro='前奏', verse='主歌', pre_chorus='预副歌', chorus='副歌', final_chorus='末段副歌',
              instrumental='器乐', interlude='间奏', outro='尾奏')
NATURAL = dict(C=0, D=2, E=4, F=5, G=7, A=9, B=11)
TYPES = {1920: 'whole', 960: 'half', 480: 'quarter', 240: 'eighth',
         120: '16th', 60: '32nd', 30: '64th', 15: '128th'}
VALUES = {n: (name, 0) for n, name in TYPES.items()}
VALUES.update({n*3//2: (name, 1) for n, name in TYPES.items() if n%2 == 0})
LEVELS = {name: max(0, i-2) for i, name in enumerate(TYPES.values())}


def beat_ticks(meter):
    return 720 if tuple(meter) == (6, 8) else 480


def signature(fifths):
    order, sign = ('FCGDAEB', 1) if fifths > 0 else ('BEADGCF', -1)
    return {s: sign for s in order[:abs(fifths)]}


def chord_spelling(chord, pc):
    """Return the degree letter and preferred accidental of a sounding chord."""
    name = chord.get('sounding_name', '').replace('♭', 'b').replace('♯', '#')
    match = re.fullmatch(r'([A-G][#b]?)([^/]*)(?:/([A-G][#b]?))?', name)
    if not match:
        return None, 0
    root, suffix, bass = match.groups()
    quality = chord.get('quality', suffix)
    def pitch(token):
        return (NATURAL[token[0]] + {'': 0, '#': 1, 'b': -1}[token[1:]]) % 12
    for token in (root, bass):
        if token and pitch(token) == pc:
            return token[0], 0
    minor = quality.startswith('m') and not quality.startswith('maj')
    letters = 'CDEFGAB'
    degrees = {6 if quality in ('dim', 'm7b5') else 8 if quality == 'aug' else 7: 4}
    if quality.startswith('sus'):
        degrees.update({2: 1} if quality == 'sus2' else {5: 3})
    else:
        degrees[3 if minor or quality == 'dim' else 4] = 2
    if '7' in quality or quality in ('9', 'm9'):
        degrees[11 if quality.startswith('maj') else 10] = 6
    if '9' in quality:
        degrees[2] = 1
    degree = degrees.get((pc - pitch(root)) % 12)
    letter = letters[(letters.index(root[0])+degree) % 7] if degree is not None else None
    if 'b' in name:
        return letter, -1
    if '#' in name:
        return letter, 1
    if root == 'F' or (minor and root in 'CDG'):
        return letter, -1
    if root in ('E', 'B') or (not minor and root in 'ADG'):
        return letter, 1
    return letter, 0


def spelling(midi, fifths, chord=None):
    defaults = signature(fifths)
    letter, direction = chord_spelling(chord, midi % 12) if chord else (None, 0)
    choices = []
    for step, pc in NATURAL.items():
        alter = (midi-pc+6) % 12 - 6
        if abs(alter) <= 1:
            choices.append(((step != letter, abs(alter) if direction else 0, -direction * alter,
                             alter != defaults.get(step, 0), abs(alter), alter if fifths < 0 else -alter),
                            (step, alter, (midi-pc-alter)//12-1)))
    return min(choices)[1]


def accidentals(events, fifths):
    # All simultaneous voices on one staff read the same previous accidental.
    state, defaults = {}, signature(fifths)
    for n in sorted(events, key=lambda n: (n['start_tick'], not n.get('grace'), n['voice'])):
        if n['pitch_midi'] is None or 'stop' in n['ties']:
            continue
        step, alt, octave = n['spell']
        key = n['staff'], step, octave
        if alt != state.get(key, defaults.get(step, 0)):
            n['accidental'] = {-1: 'flat', 0: 'natural', 1: 'sharp'}[alt]
        state[key] = alt


def beams(events, bar):
    beat = beat_ticks(bar['meter'])
    origin = bar['end_tick'] if bar.get('pickup') else bar['start_tick']
    run = []

    def flush():
        if len(run) < 2:
            return
        depths = [LEVELS[n['type']] for n in run]
        for j, (depth, n) in enumerate(zip(depths, run)):
            n['beams'] = []
            for k in range(1, depth+1):
                left = j > 0 and depths[j-1] >= k
                right = j+1 < len(run) and depths[j+1] >= k
                value = ('continue' if left and right else 'end' if left else 'begin' if right
                         else 'backward hook' if j else 'forward hook')
                n['beams'].append((k, value))

    for n in events:
        if n.get('chord') or n.get('grace'):
            continue
        if run and ((run[-1]['start_tick']-origin)//beat != (n['start_tick']-origin)//beat
                    or run[-1]['start_tick'] + run[-1]['duration_ticks'] != n['start_tick']):
            flush()
            run.clear()
        if n['pitch_midi'] is not None and LEVELS[n['type']]:
            run.append(n)
        else:
            flush()
            run.clear()
    flush()


def written_values(start, stop, origin, beat):
    """Durations stay exact. A clipped gate can end between conventional note values."""
    while start < stop:
        left = stop-start
        boundary = beat - (start-origin) % beat
        chunk = min(left, 1920)
        if boundary < beat and left > boundary and left not in (240, 480):
            chunk = boundary
        if chunk not in VALUES and chunk >= 120 and chunk%120 == 0:
            chunk = max(n for n in VALUES if n <= chunk and n%120 == 0)
        shape = min(VALUES, key=lambda n: abs(n-chunk))
        yield start, chunk, *VALUES[shape]
        start += chunk


def split_word(word, count):
    """Use observed syllable count. Spelling is only divided between written letters."""
    if count < 2 or not re.fullmatch('[a-zA-Z]+', word):
        return [word]
    lower = word.lower()
    nuclei = [m.span() for m in re.finditer('igh|oo|ee|ou|[aeiouy]', lower)]
    if len(nuclei) > count:
        # Unstressed silent e at a compound boundary, followed by a consonant.
        for i in range(1,len(nuclei)-1):
            a,b = nuclei[i]
            if lower[a:b] == 'e' and lower[b:b+1] and lower[b] not in 'aeiouy' and lower.endswith('y'):
                nuclei.pop(i)
                break
    if len(nuclei) < count:
        return [word]
    cuts = [0]
    for i, ((_, end), (start, _)) in enumerate(zip(nuclei, nuclei[1:]), 1):
        if i == count:
            break
        gap = lower[end:start]
        cut = end if len(gap) < 2 or gap in ('cr', 'tr', 'pr', 'br', 'fl', 'st') else start-1
        if gap and (lower[start:] in ('ing', 'ed') or (len(gap) == 1 and lower[start:] == 'er')):
            cut = start
        if gap.endswith('l') and len(gap)>=2 and lower[start:]=='e':
            cut = start-2
        if gap and (lower[start:] == 'y' or lower[start:].startswith('iz')):
            cut = start
        if end>1 and lower[end-1]=='e' and lower.endswith('y') and start-end==1:
            cut=end
        cuts.append(cut)
    cuts.append(len(word))
    return [word[a:b] for a, b in zip(cuts, cuts[1:])]


def vocal_events(source):
    v = source.accepted_vocal_project
    rows, owners = [], defaultdict(list)
    for i, n in enumerate(v['events']):
        if n['pitch_midi'] is None:
            continue
        copy = dict(n, id=f'v{i+1}', origin_id=n['id'], voice=1, staff=1, part=1)
        rows.append(copy)
        if n.get('lyric'):
            owners[n['lyric'].get('character_index')].append(copy)
    # Some accepted grace notes carry only the anchor id. Its last tied fragment
    # carries the slur stop. Rebuild that start only when the original ids match.
    opened, anchors = set(), defaultdict(list)
    for n in rows:
        if n.get('grace') and n.get('anchor_id'):
            anchors[n['anchor_id']].append(n)
        for mark in n.get('slurs', []):
            num = mark['number']
            if mark['type'] == 'start':
                opened.add(num)
            elif num in opened:
                opened.remove(num)
            elif anchors.get(n.get('piece_id')):
                grace = anchors[n['piece_id']].pop(0)
                grace['slurs'] = [*grace.get('slurs', []), dict(type='start', number=num)]
            else:
                raise ValueError('人声连音线缺少可核对的起点')
    for c in v.get('lyrics', {}).get('characters', []):
        syllables = c.get('english_syllables', [])
        group = owners[c['index']]
        if len(syllables) < 2 or len(group) < len(syllables):
            continue
        parts = split_word(c['text'], len(syllables))
        if len(parts) < 2 or ''.join(z['lyric'].get('text') or '' for z in group) != c['text']:
            continue
        cuts = [0]
        for i, syllable in enumerate(syllables[1:], 1):
            t = source.clock.tick(syllable['nucleus_start_seconds'])
            cuts.append(min(range(cuts[-1]+1, len(group)-len(parts)+i+1),
                            key=lambda j: abs(group[j]['start_tick']-t)))
        cuts.append(len(group))
        for i, (a, b) in enumerate(zip(cuts, cuts[1:])):
            for j in range(a, b):
                extend = None if b-a == 1 else 'start' if j == a else 'stop' if j == b-1 else 'continue'
                group[j]['lyric'] = dict(group[j]['lyric'], text=parts[i] if j == a else None,
                                         extend=extend, syllabic=('begin' if not i else 'end'
                                         if i+1 == len(parts) else 'middle') if j == a else None)
    if 'vocal_cleanup_v38' in v:
        from vocal_cleanup_v38 import verify_music
        verify_music(v,dict(v,events=rows))
    return rows


def fingers(notes):
    """Select one representative fingering per hand attack, prioritizing leaps and turns."""
    ranked = []
    for hand in ('left', 'right'):
        prev = None
        data = sorted([n for n in notes if n['hand'] == hand], key=lambda n: n['on_tick'])
        for t, chord in groupby(data, key=lambda n: n['on_tick']):
            chord = list(chord)
            n = max(chord, key=lambda z: (z['voice_role'] == 'melody', z['pitch_midi']))
            if not n.get('finger'):
                continue
            leap = abs(prev['pitch_midi']-n['pitch_midi']) if prev else 0
            score = min(leap, 12)
            if not prev or prev['section_id'] != n['section_id'] or t-prev['written_end_tick'] >= 480:
                score += 18
            if len(chord) >= 3:
                score += 5
            if prev and n['voice_role'] == 'melody' and (n['pitch_midi']-prev['pitch_midi'])*(
                    n['finger']-prev['finger']) < 0:
                score += 14
            if score:
                ranked.append((-score, t, hand, n['id']))
            prev = n
    taken, selected = defaultdict(list), set()
    for _, t, hand, ident in sorted(ranked):
        if not any(abs(t-u)<480 for u in taken[hand]):
            selected.add(ident)
            taken[hand].append(t)
        if len(selected) >= round(.09*len(notes)):
            break
    return selected


def piano_groups(notes):
    for hand, main in (('right', 1), ('left', 3)):
        groups = defaultdict(list)
        for n in notes:
            if n['hand'] == hand:
                groups[n['on_tick'], n['written_end_tick']].append(n)
        until = {main: -1, main+1: -1}
        def priority(item):
            (a, end), chord = item
            return a, not any(n['voice_role'] in ('melody', 'bass') for n in chord), -end
        for (a, end), chord in sorted(groups.items(), key=priority):
            voice = main if until[main] <= a else main+1
            if until[voice] > a or end <= a:
                raise ValueError('手内存在超过两个同时独立的声部，或记谱时长无效')
            until[voice] = end
            yield a, end, voice, sorted(chord, key=lambda n: n['pitch_midi'])


def fill(events, part, voice, bar):
    first, last = bar['start_tick'], bar['end_tick']
    staff = 1 if voice <= 2 else 2
    def gap(a, b):
        if voice in (2, 4) or b<=a:
            return
        if a == first and b == last:
            chunks = [(a, b-a, 'whole', 0)]
        else:
            chunks = written_values(a, b, first, beat_ticks(bar['meter']))
        for t, dur, typ, dots in chunks:
            yield dict(id=f'r{part}_{voice}_{t}', start_tick=t, duration_ticks=dur,
                       type=typ, dots=dots, ties=[], voice=voice, part=part, staff=staff,
                       pitch_midi=None, full_rest=(dur == last-first), hidden=(dur < 60 and part==2))
    pos = first
    for n in events:
        if not n.get('chord'):
            if n['start_tick'] < pos:
                raise ValueError(('声部重叠', n['id'], pos))
            yield from gap(pos, n['start_tick'])
            pos = n['start_tick']+n['duration_ticks']
        yield n
    if pos > last:
        raise ValueError(('音符越过小节线', bar['number']))
    yield from gap(pos, last)


def plan(source, arr):
    if arr.binding != source.binding or arr.score_end_tick != source.clock.total_ticks:
        raise ValueError('源版本或曲终不符')
    bars = [dict(b, key=source.clock.key(b['start_tick']), lanes=defaultdict(list),
                 harmonies=[], cues=[], pedals=[]) for b in source.actual_measure_timeline]
    starts = [b['start_tick'] for b in bars]
    def locate(t):
        return bars[bisect_right(starts, t)-1]
    changes = sorted(source.chords, key=lambda c: c['start_tick'])
    times = [c['start_tick'] for c in changes]
    for chord in changes:
        locate(chord['start_tick'])['harmonies'].append(chord)
    for cue in source.accepted_vocal_project.get('unpitched_lyric_cues', []):
        locate(cue['start_tick'])['cues'].append(cue)
    for e in arr.pedal:
        locate(e['tick'])['pedals'].append(e)
    for tick, label in sections(arr):
        locate(tick)['section'] = LABELS.get(label, label)
    prev_dynamic = None
    sounding = {n['measure'] for n in arr.notes}
    for b, a in zip(bars, arr.form_plan['bar_assignments'], strict=True):
        energy = a['energy']
        dyn = 'p' if energy < .32 else 'mp' if energy < .55 else 'mf' if energy < .8 else 'f'
        if b['number'] in sounding and (prev_dynamic is None or ('section' in b and dyn != prev_dynamic)):
            b['dynamic'] = prev_dynamic = dyn
    tie = None
    for n in vocal_events(source):
        bar = locate(n['start_tick'])
        if 'stop' in n['ties']:
            if not tie or tie[:2] != (n['pitch_midi'], n['start_tick']):
                raise ValueError(('人声延音不连续', n['id']))
            n['spell'] = tie[2]
        else:
            n['spell'] = spelling(n['pitch_midi'], bar['key']['fifths'])
        if not n.get('grace'):
            tie = (n['pitch_midi'], n['start_tick']+n['duration_ticks'], n['spell']) if 'start' in n['ties'] else None
        bar['lanes'][1, 1].append(n)
    if tie:
        raise ValueError('曲终人声延音未闭合')
    selected = fingers(arr.notes)
    for start, stop, voice, chord in piano_groups(arr.notes):
        pos, piece = start, 0
        key = locate(start)['key']
        index = bisect_right(times, start) - 1
        active = changes[index] if index >= 0 and start < changes[index].get('end_tick', stop) else None
        # Ties crossing a bar, key or chord change keep the original attack spelling.
        pitches = [spelling(n['pitch_midi'], key['fifths'], active) for n in chord]
        while pos < stop:
            b = locate(pos)
            end = min(stop, b['end_tick'])
            if end <= pos:
                raise ValueError('钢琴记谱超出时间轴')
            for t, dur, typ, dots in written_values(pos, end, b['start_tick'], beat_ticks(b['meter'])):
                ties = (['stop'] if t > start else []) + (['start'] if t+dur < stop else [])
                for j, n in enumerate(chord):
                    b['lanes'][2, voice].append(dict(
                        part=2, voice=voice, staff=1 if voice <= 2 else 2, chord=j>0, ties=ties,
                        type=typ, dots=dots, start_tick=t, duration_ticks=dur, pitch_midi=n['pitch_midi'],
                        id=n['id'] if not piece else f'{n["id"]}_t{piece}', origin_id=n['id'],
                        spell=pitches[j],
                        finger=n.get('finger') if not piece and n['id'] in selected else None))
                piece += 1
            pos = end
    for b in bars:
        lanes = b['lanes']
        for key in ((1, 1), (2, 1), (2, 3)):
            lanes.setdefault(key, [])
        for (part, voice), events in lanes.items():
            lane = list(fill(events, part, voice, b))
            beams(lane, b)
            lanes[part, voice] = lane
        for part in (1, 2):
            accidentals([n for (p, _), seq in lanes.items() if p == part for n in seq], b['key']['fifths'])
    return bars
