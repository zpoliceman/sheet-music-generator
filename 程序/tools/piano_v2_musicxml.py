"""MusicXML 4.0 score + MXL packaging. The reader walks the serialized time cursor."""
from __future__ import annotations
from collections import defaultdict
from pathlib import Path
import re
import xml.etree.ElementTree as ET
from zipfile import ZipFile, ZIP_DEFLATED

from piano_v2_notation import NATURAL, plan

KINDS = {'': 'major', 'm': 'minor', 'maj7': 'major-seventh', '7': 'dominant',
         'm7': 'minor-seventh', 'm7b5': 'half-diminished', 'add9': 'major',
         'sus2': 'suspended-second', 'sus4': 'suspended-fourth', 'dim': 'diminished',
         'aug': 'augmented', '9': 'dominant-ninth', 'm9': 'minor-ninth'}
SIGNS = {'#': 1, 'b': -1, '': 0}


def tag(parent, name, text=None, **attrs):
    node = ET.SubElement(parent, name, {k.replace('_', '-'): str(v) for k, v in attrs.items()})
    if text is not None:
        node.text = str(text)
    return node


def harmony(m, c):
    node = tag(m, 'harmony', id=c['chord_id'], placement='above')
    name, _, bass = c['sounding_name'].partition('/')
    root = re.match('[A-G][#b]?', name)[0]
    quality = c['quality']
    if name != root+quality:
        raise ValueError(name)
    def pitch(label, token):
        obj = tag(node, label)
        tag(obj, label+'-step', token[0])
        if token[1:]:
            tag(obj, label+'-alter', SIGNS[token[1:]])
    pitch('root', root)
    kind = tag(node, 'kind', KINDS[quality])
    if quality not in ('', 'add9'):
        kind.set('text', quality)
    if bass:
        pitch('bass', bass)
    if quality == 'add9':
        d = tag(node, 'degree')
        tag(d, 'degree-value', 9)
        tag(d, 'degree-alter', 0)
        tag(d, 'degree-type', 'add')
    if c['at']:
        tag(node, 'offset', c['at'])
    tag(node, 'staff', 1)


def direction(m, kind, value, staff, offset=0, ident=None):
    d = tag(m, 'direction', placement='below' if kind in ('pedal', 'dynamics') else 'above')
    if ident:
        d.set('id', ident)
    typ = tag(d, 'direction-type')
    if kind == 'pedal':
        tag(typ, 'pedal', type='start' if value >= 64 else 'stop', line='yes', sign='yes')
    elif kind == 'dynamics':
        tag(tag(typ, 'dynamics'), value)
    else:
        tag(typ, kind, value)
    if offset:
        tag(d, 'offset', offset, sound='yes')
    tag(d, 'staff', staff)


def put_note(m, n, multi):
    note = tag(m, 'note', id=n['id'])
    if n.get('hidden'):
        note.set('print-object', 'no')
    if n.get('grace'):
        grace = tag(note, 'grace', slash='yes')
        if 'grace_steal_percent' in n:
            grace.set('steal-time-following', f"{n['grace_steal_percent']:.6f}")
    if n.get('chord'):
        tag(note, 'chord')
    if n['pitch_midi'] is None:
        rest = tag(note, 'rest')
        if n.get('full_rest'):
            rest.set('measure', 'yes')
    else:
        step, alter, octave = n['spell']
        p = tag(note, 'pitch')
        tag(p, 'step', step)
        if alter:
            tag(p, 'alter', alter)
        tag(p, 'octave', octave)
    if not n.get('grace'):
        tag(note, 'duration', n['duration_ticks'])
    for tie in n['ties']:
        tag(note, 'tie', type=tie)
    tag(note, 'voice', n['voice'])
    if not n.get('full_rest'):
        tag(note, 'type', n['type'])
        for _ in range(n['dots']):
            tag(note, 'dot')
    if 'accidental' in n:
        tag(note, 'accidental', n['accidental'])
    if multi and 'spell' in n and n['type'] != 'whole':
        tag(note, 'stem', 'up' if n['voice']%2 else 'down')
    tag(note, 'staff', n['staff'])
    for k, state in n.get('beams', []):
        tag(note, 'beam', state, number=k)
    if n['ties'] or n.get('slurs') or n.get('finger'):
        marks = tag(note, 'notations')
        for tie in n['ties']:
            tag(marks, 'tied', type=tie)
        for slur in n.get('slurs', []):
            tag(marks, 'slur', type=slur['type'], number=slur['number'])
        if n.get('finger'):
            tag(tag(marks, 'technical'), 'fingering', n['finger'],
                placement='above' if n['staff'] == 1 else 'below')
    if n.get('lyric'):
        lyric = tag(note, 'lyric', number=1)
        data = n['lyric']
        if data.get('text') is not None:
            tag(lyric, 'syllabic', data.get('syllabic') or 'single')
            tag(lyric, 'text', data['text'])
        if data.get('extend'):
            tag(lyric, 'extend', type=data['extend'])


def attributes(m, b, prev, part):
    first = prev is None
    key = first or b['key'] != prev['key']
    meter = first or b['meter'] != prev['meter']
    if not key and not meter:
        return
    attr = tag(m, 'attributes')
    if first:
        tag(attr, 'divisions', 480)
    if key:
        k = tag(attr, 'key')
        tag(k, 'fifths', b['key']['fifths'])
        tag(k, 'mode', b['key']['mode'])
    if meter:
        time = tag(attr, 'time')
        tag(time, 'beats', b['meter'][0])
        tag(time, 'beat-type', b['meter'][1])
    if first:
        if part == 2:
            tag(attr, 'staves', 2)
            tag(attr, 'part-symbol', 'brace')
        for staff in range(1, part+1):
            clef = tag(attr, 'clef', number=staff)
            tag(clef, 'sign', 'G' if staff == 1 else 'F')
            tag(clef, 'line', 2 if staff == 1 else 4)


def score(source, bars, breaks=None):
    root = ET.Element('score-partwise', version='4.0')
    tag(tag(root, 'work'), 'work-title', source.song)
    info = tag(root, 'part-list')
    for i, label in enumerate(('人声', '钢琴'), 1):
        tag(tag(info, 'score-part', id=f'P{i}'), 'part-name', label)
    for p in (1, 2):
        part = tag(root, 'part', id=f'P{p}')
        prev = None
        for b in bars:
            num, start, end = b['number'], b['start_tick'], b['end_tick']
            m = tag(part, 'measure', number=num)
            if end-start != 1920*b['meter'][0]/b['meter'][1]:
                m.set('implicit', 'yes')
            if breaks and num in breaks:
                tag(m, 'print', **{breaks[num]: 'yes'})
            attributes(m, b, prev, p)
            if p == 1:
                if b.get('section'):
                    direction(m, 'rehearsal', b['section'], 1)
                for j, c in enumerate(b['cues']):
                    direction(m, 'words', c.get('label', '轻声')+' '+c['text'], 1,
                              c['start_tick']-start, f'cue{num}_{j}')
            else:
                for c in b['harmonies']:
                    harmony(m, c)
                if b.get('dynamic'):
                    direction(m, 'dynamics', b['dynamic'], 1)
                for e in b['pedals']:
                    direction(m, 'pedal', e['value'], 2, e['tick']-start)
            pos = start
            for (pid, v), events in sorted(b['lanes'].items()):
                if pid != p:
                    continue
                if pos != start:
                    tag(tag(m, 'backup'), 'duration', pos-start)
                    pos = start
                def forward(t):
                    if t > pos:
                        move = tag(m, 'forward')
                        tag(move, 'duration', t-pos)
                        tag(move, 'voice', v)
                        tag(move, 'staff', 1 if v < 3 else 2)
                for n in events:
                    if not n.get('chord'):
                        forward(n['start_tick'])
                        pos = n['start_tick']+n['duration_ticks']
                    put_note(m, n, (pid, v if v%2 == 0 else v+1) in b['lanes'])
                forward(end)
                pos = end
            if b is bars[-1]:
                tag(tag(m, 'barline', location='right'), 'bar-style', 'light-heavy')
            prev = b
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)


def _check(condition, where):
    if not condition:
        raise ValueError(f'MusicXML 回读差异 {where}')


def _sound_name(node):
    def token(name):
        step = node.findtext(name+'/'+name+'-step')
        alt = int(node.findtext(name+'/'+name+'-alter', '0'))
        return step + {1: '#', 0: '', -1: 'b'}[alt]
    kind = node.find('kind')
    quality = 'add9' if node.findtext('degree/degree-value') == '9' else kind.get('text', '')
    _check(kind.text == KINDS[quality], '和弦性质')
    return token('root')+quality+('/'+token('bass') if node.find('bass') is not None else '')


def readback(data, source, arr, bars):
    root = ET.fromstring(data)
    parts = root.findall('part')
    _check(root.get('version') == '4.0' and [p.get('id') for p in parts] == ['P1','P2'], '版本或声部')
    expected = {n['id']: n for b in bars for lane in b['lanes'].values() for n in lane}
    seen, played, lyrics, ties = set(), defaultdict(list), defaultdict(list), {}
    harmonies, cues, pedal, count = [], [], [], 0
    for pid, part in enumerate(parts, 1):
        meter = key = None
        for m, b in zip(part.findall('measure'), bars, strict=True):
            pos, end = b['start_tick'], b['end_tick']
            attack = None
            _check(int(m.get('number')) == b['number'], '小节号')
            for node in m:
                if node.tag == 'attributes':
                    if node.find('divisions') is not None:
                        _check(int(node.findtext('divisions')) == 480, '拍分辨率')
                    if node.find('key') is not None:
                        key = int(node.findtext('key/fifths')), node.findtext('key/mode')
                    if node.find('time') is not None:
                        meter = [int(node.findtext('time/'+k)) for k in ('beats','beat-type')]
                if node.tag in ('backup', 'forward'):
                    delta = int(node.findtext('duration'))
                    pos += delta if node.tag == 'forward' else -delta
                    _check(delta > 0 and b['start_tick'] <= pos <= end, '声部游标越界')
                    attack = None
                if node.tag == 'harmony':
                    harmonies.append((pid, int(node.findtext('staff')), node.get('id'),
                                      pos+int(node.findtext('offset', '0')), _sound_name(node)))
                if node.tag == 'direction':
                    when = pos+int(node.findtext('offset', '0'))
                    if node.find('direction-type/pedal') is not None:
                        pedal.append((when, node.find('direction-type/pedal').get('type')))
                    if node.find('direction-type/words') is not None:
                        cues.append((when, node.findtext('direction-type/words')))
                if node.tag != 'note':
                    continue
                ident = node.get('id')
                _check(ident in expected and ident not in seen, ident)
                seen.add(ident)
                n = expected[ident]
                grace = node.find('grace') is not None
                chord = node.find('chord') is not None
                dur = int(node.findtext('duration','0'))
                if not chord:
                    attack, pos = pos, pos+dur
                staff, voice = int(node.findtext('staff')), int(node.findtext('voice'))
                _check((pid, staff, voice, attack, dur, chord, grace) ==
                       (n['part'], n['staff'], n['voice'], n['start_tick'], n['duration_ticks'],
                        bool(n.get('chord')), bool(n.get('grace'))), ident+' 起止或声部')
                _check(node.findtext('type') == (None if n.get('full_rest') else n['type'])
                       and len(node.findall('dot')) == n['dots']
                       and node.findtext('accidental') == n.get('accidental')
                       and [(int(x.get('number')), x.text) for x in node.findall('beam')] == n.get('beams', []),
                       ident+' 音形')
                if node.find('rest') is not None:
                    _check(n['pitch_midi'] is None and (node.get('print-object')=='no') ==
                           bool(n.get('hidden')) and node.find('lyric') is None, ident+' 休止')
                    continue
                count += 1
                step = node.findtext('pitch/step')
                alt, octv = int(node.findtext('pitch/alter', '0')), int(node.findtext('pitch/octave'))
                midi = NATURAL[step]+alt+12*(octv+1)
                _check((step, alt, octv) == n['spell'] and midi == n['pitch_midi'], ident+' 音高')
                _check(node.findtext('notations/technical/fingering') ==
                       (str(n['finger']) if n.get('finger') else None), ident+' 指法')
                if grace:
                    _check(node.find('grace').get('slash') == 'yes' and
                           abs(float(node.find('grace').get('steal-time-following','0'))-
                               n.get('grace_steal_percent',0)) < 1e-6, ident+' 倚音')
                types = [t.get('type') for t in node.findall('tie')]
                _check(types == [t.get('type') for t in node.findall('notations/tied')] == n['ties']
                       and [(t.get('type'), int(t.get('number'))) for t in node.findall('notations/slur')] ==
                       [(x['type'], x['number']) for x in n.get('slurs', [])], ident+' 延音或连音')
                addr = pid, staff, voice, midi
                if 'stop' in types:
                    _check(ties.pop(addr, None) == (attack, n['spell']), ident+' 延音连接')
                if 'start' in types:
                    _check(addr not in ties, ident+' 重复延音')
                    ties[addr] = attack+dur, n['spell']
                ly = n.get('lyric') or {}
                ext = node.find('lyric/extend')
                txt = node.findtext('lyric/text')
                _check(len(node.findall('lyric')) == int(bool(ly)) and
                       (txt, ext.get('type') if ext is not None else None, node.findtext('lyric/syllabic')) ==
                       (ly.get('text'), ly.get('extend'), (ly.get('syllabic') or 'single') if ly.get('text') else None),
                       ident+' 歌词')
                if txt:
                    lyrics[ly.get('character_index')].append(txt)
                played[pid, n['origin_id']].append((attack, attack+dur, midi, staff, voice, types))
            _check(pos == end and meter == list(b['meter']) and key == (b['key']['fifths'], b['key']['mode']),
                   f'{pid} 第 {b["number"]} 小节长度、调号或拍号')
    _check(seen == set(expected) and not ties, '有音符遗漏或悬空延音')
    originals = defaultdict(list)
    voice = source.accepted_vocal_project
    for e in voice['events']:
        if e['pitch_midi'] is None:
            continue
        t = e['start_tick']
        _check(played.pop((1, e['id'])) == [(t, t+e['duration_ticks'], e['pitch_midi'], 1, 1, e['ties'])],
               e['id']+' 原始人声')
        ly = e.get('lyric') or {}
        if ly.get('text'):
            originals[ly.get('character_index')].append(ly['text'])
    _check({k: ''.join(v) for k, v in originals.items()} == {k: ''.join(v) for k, v in lyrics.items()}, '原词')
    for e in arr.notes:
        seq = played.pop((2, e['id']))
        _check(seq[0][0] == e['on_tick'] and seq[-1][1] == e['written_end_tick']
               and all(y[0] == x[1] and 'start' in x[-1] and 'stop' in y[-1] for x,y in zip(seq, seq[1:]))
               and all(z[2] == e['pitch_midi'] and z[3] == (1 if e['hand']=='right' else 2) for z in seq),
               e['id']+' 钢琴实音')
    _check(not played and pedal == [(e['tick'], 'start' if e['value'] >= 64 else 'stop') for e in arr.pedal],
           '多余音符或踏板差异')
    _check(harmonies == [(2, 1, e['chord_id'], e['start_tick'], e['sounding_name']) for e in source.chords],
           '和声差异')
    _check(cues == [(c['start_tick'], c.get('label','轻声')+' '+c['text'])
                    for c in voice.get('unpitched_lyric_cues', [])], '无音高提示')
    return dict(pitched=count, piano=len(arr.notes), harmonies=len(harmonies), cues=len(cues), differences=0,
                fingering=len(root.findall('.//fingering')), grace=len(root.findall('.//grace')))


def export(folder, source, arr, bars=None, breaks=None):
    bars = bars or plan(source, arr)
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / '钢琴弹唱谱.musicxml'
    path.write_bytes(score(source, bars, breaks))
    data = path.read_bytes()
    stats = readback(data, source, arr, bars)
    mxl = path.with_suffix('.mxl')
    mime = 'application/vnd.recordare.musicxml'
    container = ET.Element('container')
    tag(tag(container, 'rootfiles'), 'rootfile', full_path='score.musicxml', media_type=mime+'+xml')
    with ZipFile(mxl, 'w') as f:
        f.writestr('mimetype', mime)
        f.writestr('META-INF/container.xml', ET.tostring(container, encoding='utf-8', xml_declaration=True), ZIP_DEFLATED)
        f.writestr('score.musicxml', data, ZIP_DEFLATED)
    with ZipFile(mxl) as f:
        item = ET.fromstring(f.read('META-INF/container.xml')).find('rootfiles/rootfile')
        _check(f.testzip() is None and f.read(item.get('full-path')) == data, '压缩乐谱')
    return stats
