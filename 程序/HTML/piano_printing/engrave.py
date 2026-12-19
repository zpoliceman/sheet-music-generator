"""MusicXML -> Verovio -> MEI audit -> SVG. Only the isolated piano renderer imports this."""
from __future__ import annotations
from collections import Counter
from fractions import Fraction
from pathlib import Path
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

from piano_v2_musicxml import export
from piano_v2_notation import plan, NATURAL
from piano_v2_stage import unpack

HERE = Path(__file__).resolve().parent
ID = '{http://www.w3.org/XML/1998/namespace}id'


def harmony_tick(tstamp, beat_type):
    return round((Fraction(str(tstamp))-1)*480*4/int(beat_type))


def display_chord(text):
    return text.translate(str.maketrans({'b': '♭', '#': '♯'}))


def row_weight(b):
    events = b['lanes'][1, 1]
    words = [e['lyric']['text'] for e in events if (e.get('lyric') or {}).get('text')]
    mm = sum(1.72 if c.isascii() else 3.85 for c in ''.join(words)) + len(words)*.75
    columns = {e['start_tick'] for lane in b['lanes'].values() for e in lane if e['pitch_midi'] is not None}
    return max(19+len(columns)*2.35, mm+5, len(b['harmonies'])*13)


def turn_window(arr, tick, clock):
    """Seconds between attacks and the part of that time entirely free of keys."""
    seconds = clock.seconds
    windows = []
    for hand in ('right', 'left'):
        group = [n for n in arr.notes if n['hand']==hand]
        prior = [n for n in group if n['on_tick']<tick]
        attack = max((n['on_tick'] for n in prior), default=0)
        release = max((n['key_up_tick'] for n in prior), default=0)
        next_on = min((n['on_tick'] for n in group if n['on_tick']>=tick),default=arr.score_end_tick)
        windows.append(dict(hand=hand, free=round(max(0., seconds(next_on)-seconds(release)),4),
                            interval=round(seconds(next_on)-seconds(attack),4)))
    return windows


def turn_cost(windows):
    # Prefer a hand free for 0.5 s. In a continuous passage favour long notes.
    free = max(w['free'] for w in windows)
    span = max(w['interval'] for w in windows)
    return 5*max(0,1-free/.50) + 4*max(0,1-span/1.2)


def paginate(bars, arr, clock):
    """Joint shortest path over measure number and system index within each page."""
    w = [row_weight(b) for b in bars]
    size = len(bars)
    turns = [turn_cost(turn_window(arr, b['end_tick'],clock)) for b in bars]
    costs = {(0, 0): (0., [])}
    for i in range(size):
        for line in range(3):
            if (i, line) not in costs:
                continue
            value, path = costs[i, line]
            for length in (3, 4, 5):
                j = i+length
                if j > size:
                    continue
                width = sum(w[i:j])
                price = 2+((width-152)/42)**2 + (max(0, width-177)/17)**2
                if j < size:
                    if bars[j].get('section'):
                        price -= 1
                    if line == 2:
                        price += turns[j-1]
                key = j, (line+1)%3
                if key not in costs or costs[key][0] > value+price:
                    costs[key] = value+price, [*path, (i, j)]
    if (size, 0) not in costs:
        raise ValueError('整曲无法分成每行 3 至 5 小节、每页 3 行')
    rows = costs[size, 0][1]
    breaks = {a+1: 'new-page' if i%3 == 0 else 'new-system' for i, (a, _) in enumerate(rows) if i}
    return rows, breaks


def mei_check(text, bars):
    tree = ET.fromstring(text)
    for el in tree.iter():
        el.tag = el.tag.rsplit('}', 1)[-1]
    expected, seen, mapping = {}, set(), {}
    for b in bars:
        for (pid, voice), lane in b['lanes'].items():
            for note in lane:
                if note['pitch_midi'] is not None:
                    expected[note['id']] = (b['number'], pid-1+note['staff'], voice, note)
    harmony_count, stamp4 = 0, 0
    for m, bar in zip(tree.findall('.//measure'), bars, strict=True):
        number, unit = bar['number'], bar['meter'][1]
        if int(m.get('n')) != number:
            raise ValueError(('MEI 小节', number, m.attrib))
        for staff in m.findall('staff'):
            sn = int(staff.get('n'))
            for layer in staff.findall('layer'):
                voice = int(layer.get('n'))
                parents = {child: node for node in layer.iter() for child in node}
                cursor, attacks = bar['start_tick'], {}
                for evt in layer.iter():
                    if evt.tag in ('rest', 'space', 'note', 'chord') and evt.get('dur.ppq') is not None:
                        attacks[evt] = cursor
                        cursor += int(evt.get('dur.ppq'))
                for note in layer.iter('note'):
                    key = note.get(ID)
                    bn, st, v, n = expected[key]
                    if (bn, st, v) != (number, sn, voice) or key in seen:
                        raise ValueError(('MEI 声部', key, number, sn, voice, bn, st, v))
                    seen.add(key)
                    when = attacks.get(note, attacks.get(parents[note]))
                    if when != n['start_tick']:
                        raise ValueError(('MEI 起音', key, when, n['start_tick']))
                    alteration = note.find('accid')
                    alt = next((elem.get(k) for elem in (note, alteration) if elem is not None
                                for k in ('accid.ges','accid') if elem.get(k)), 'n')
                    pitch = 12*(1+int(note.get('oct')))+NATURAL[note.get('pname').upper()]+{'f':-1,'n':0,'s':1}[alt]
                    dur = int(note.get('dur.ppq', parents[note].get('dur.ppq', '0')))
                    syl = ''.join(''.join(s.itertext()) for s in note.iter('syl'))
                    if ((pitch, dur, bool(note.get('grace')), syl.strip()) !=
                        (n['pitch_midi'], n['duration_ticks'], bool(n.get('grace')),
                         (n.get('lyric') or {}).get('text') or '')):
                        raise ValueError(('MEI 音符', key, pitch, dur, syl, str(n)[:360]))
        wanted = {(2, number, c['at'], i): c for i,c in enumerate(bar['harmonies'])}
        for i, node in enumerate(m.findall('harm')):
            at = harmony_tick(node.get('tstamp'), unit)
            addr = int(node.get('staff')), number, at, i
            if addr not in wanted:
                raise ValueError(('MEI 和弦拍位', addr, list(wanted)))
            chord = wanted.pop(addr)
            label = ''.join(node.itertext()).strip().replace('(add9)', 'add9').replace('♭','b').replace('♯','#')
            if label != chord['sounding_name']:
                raise ValueError(('MEI 响音和弦', number, label, chord))
            mapping[node.get(ID)] = chord['chord_id']
            harmony_count += 1
            stamp4 += int(unit == 8 and at == 720)
        if wanted:
            raise ValueError(('MEI 和弦缺失', wanted))
    if seen != expected.keys() or len(mapping) != harmony_count:
        raise ValueError(('MEI 遗漏', list(expected.keys()-seen)[:5]))
    counts = Counter(t.tag for t in tree.iter())
    for kind, total in [('tie', sum('start' in n['ties'] for *_, n in expected.values())),
                        ('slur', sum(x['type']=='start' for *_, n in expected.values() for x in n.get('slurs', [])))]:
        if counts[kind] != total:
            raise ValueError(('MEI 连线', kind, counts[kind], total))
    return dict(notes=len(seen), harmonies=harmony_count, eighth_stamp4=stamp4,
                slurs=counts['slur'], ties=counts['tie']), mapping


def layout_data(b, carry, ids):
    info = dict(number=b['number'], start=b['start_tick'], end=b['end_tick'],
                section=b.get('section'), dynamic=b.get('dynamic'), notes=[], cues=b['cues'],
                pedals=b['pedals'], down=carry, chords=[])
    for seq in b['lanes'].values():
        for n in seq:
            if n['pitch_midi'] is not None:
                info['notes'].append(dict(id=n['id'], t=n['start_tick'], staff=n['staff']+n['part']-1,
                                          finger=n.get('finger'), lyric=n.get('lyric'), grace=n.get('grace')))
    for c in b['harmonies']:
        info['chords'].append(dict(id=ids[c['chord_id']], at=c['start_tick'], text=display_chord(c['sounding_name'])))
    return info


def curve_staves(mei, bars):
    # Wide slurs below the vocal staff can sit closer to the piano. Preserve the
    # original note's staff even on the continuation of a multi-system curve.
    staff = {n['id']: n['staff']+n['part']-2 for b in bars
             for seq in b['lanes'].values() for n in seq if n['pitch_midi'] is not None}
    result = {}
    for node in ET.fromstring(mei).iter():
        if node.tag.rsplit('}',1)[-1] in ('tie','slur'):
            note = node.get('startid','').lstrip('#')
            if note in staff:
                result[node.get(ID)] = staff[note]
    return result


def prepare(path):
    import verovio
    src, arr = unpack(path)
    folder = Path('out') / Path(path).name.split('.')[0]
    bars = plan(src, arr)
    rows, breaks = paginate(bars, arr, src.clock)
    stats = export(folder, src, arr, bars, breaks)
    tk = verovio.toolkit()
    options = dict(breaks='encoded', pageWidth=2100, pageHeight=3080, scale=40, header='none',
                   footer='none', svgViewBox=True, spacingStaff=17, spacingBraceGroup=13,
                   minLastJustification=0.0,
                   spacingLinear=.22, spacingNonLinear=.54, lyricSize=4.2,
                   lyricWordSpace=1, svgFormatRaw=True, adjustPageHeight=True)
    if not tk.setOptions(options) or not tk.loadFile(str(folder/'钢琴弹唱谱.musicxml')):
        raise ValueError(tk.getLog())
    mei = tk.getMEI()
    checks, mapping = mei_check(mei, bars)
    ids = {v: k for k,v in mapping.items()}
    if tk.getPageCount()*3 != len(rows):
        raise ValueError(('分页', tk.getPageCount(), len(rows)))
    data = []
    down = False
    for b in bars:
        data.append(layout_data(b, down, ids))
        for e in b['pedals']:
            down = e['value'] >= 64
    pages = []
    for i in range(tk.getPageCount()):
        pages.append(dict(svg=tk.renderToSVG(i+1), rows=[data[a:z] for a,z in rows[3*i:3*i+3]]))
    report = dict(song=src.song, version=tk.getVersion(), xml=stats, mei=checks, inputs=src.summary,
                  systems=[[a+1,z] for a,z in rows], changes=[(b['number'], b['meter'], b['key']['label'])
                  for i,b in enumerate(bars) if not i or (b['meter'],b['key']) !=
                  (bars[i-1]['meter'],bars[i-1]['key'])], pages=len(pages))
    report['page_turn_windows'] = [dict(after=z,hands=turn_window(arr, bars[z-1]['end_tick'],src.clock))
                                   for _,z in rows[2:-1:3]]
    (folder/'layout.json').write_text(json.dumps(dict(song=src.song, pages=pages,
                                       curves=curve_staves(mei,bars)), ensure_ascii=False))
    (folder/'music.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(src.song, stats, checks, len(pages), flush=True)
    return folder


if __name__ == '__main__':
    for infile in sys.argv[1:]:
        out = prepare(infile)
        if os.environ.get('ONLY_SCORE') != '1':
            subprocess.run([os.environ['CHROME'], str(HERE/'browser.py'), str(out)], check=True)
            from proof import audit_pdf
            audit_pdf(out)
