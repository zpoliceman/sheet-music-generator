"""给已经编好的六线谱附左手提示。只读乐谱，不参与和声、弦位或夹位求解。"""
from bisect import bisect_left
from collections import Counter, defaultdict
from pathlib import Path
from xml.etree import ElementTree as ET
import json

from accompaniment_analysis import CHORD_TYPES
from accompaniment_arrange import TUNING, grip_info
from approved_guitar_grips import approved, approved_fingering, chord_key
from guitar_capo import capo_at
from guitar_chord_diagrams import draw_diagram
from guitar_full_grips import diagram_name, full_entries, song_grip


def reference_grip(key, played):
    usual=dict(song_grip(*key,compact=True))
    if not usual or not played:
        return usual
    def effort(held):
        barre=grip_info(held)['barre']
        changes=distance=0
        for (string,fret),count in played.items():
            base=held.get(string,0)
            if barre and barre[0]<=string<=barre[1]:
                base=max(base,barre[2])
            changes+=count*(base!=fret)
            distance+=count*abs(base-fret)
        return changes,distance,held!=usual,max(held.values())
    # 只在常用低把位中比一比实际要挪动几下；个别旋律音总能自行加按。
    options=[held for _,held,_ in full_entries(*key,compact=True)
             if max(held.values())<=max(4,max(usual.values()))]
    return min([usual,*options],key=effort)


def partial_grip(chord, capo):
    """从常用指型中只留下原和弦的音，例如 D5 只保留 D 和 A。"""
    root, quality = chord['root_pc'], chord['quality']
    allowed = set(chord.get('pitch_classes') or [(root+i)%12 for i in CHORD_TYPES.get(quality,())])
    if not allowed:
        return {}
    candidates = []
    for basis in dict.fromkeys((quality, '', 'm', 'sus4', 'sus2')):
        held = dict(song_grip(root,basis,root,capo,compact=True))
        kept = {s:f for s,f in held.items() if (TUNING[s]+capo+f)%12 in allowed}
        pitches = {(TUNING[s]+capo+f)%12 for s,f in kept.items()}
        if root in pitches and grip_info(kept):
            lowest=min(TUNING[s]+capo+f for s,f in kept.items())%12
            rank=(len(pitches),lowest==chord.get('bass_pc',root),len(kept),-max(kept.values()))
            candidates.append((rank,kept))
    return max(candidates,key=lambda option:option[0])[1] if candidates else {}


def opening_no_chord(project):
    bars = project.get('harmony_v2', {}).get('measures', ())
    if not bars or bars[0]['events']:
        return False
    first = bars[0]
    return any(row['name'] == 'N.C.' and row['start_tick'] <= first['start_tick']
               and row['end_tick'] >= first['end_tick']
               for row in project['arrangements']['guitar'].get('readable_harmony', ()))


def chart_library(project):
    if project.get('printed_default_source') and project.get('published_default_guide'):
        return project['published_default_guide']
    guitar = project['arrangements']['guitar']
    shared = project['shared_analysis']
    harmony = guitar.get('readable_harmony') or shared.get('arranged_harmony') or shared.get('harmony', [])
    no_chord = sorted((h['start_tick'], h['end_tick']) for h in harmony if h.get('name') == 'N.C.')
    shapes = {}
    templates = {}
    intervals = []
    for chart in guitar.get('fingering_diagrams', []):
        # 器乐参考图由下方的段落和和弦窗生成。逐行谱所需的同一张图不计为唱段。
        if chart.get('source')=='instrumental_pure_strum':
            continue
        key = (chart.get('root_pc'), chart.get('quality'), chart.get('bass_pc'), chart.get('capo', 0))
        shapes.setdefault(key, chart)
        start, end = chart['start_tick'], chart['end_tick']
        for a,b in no_chord:
            if a>=end:
                break
            if b<=start:
                continue
            if start<a:
                intervals.append((start,a,chart,'sung'))
            start=b
        if start<end:
            intervals.append((start,end,chart,'sung'))

    onsets = sorted({n['start_tick'] for n in guitar.get('notes', [])})
    instrumental = ('intro','interlude','outro','instrumental')
    sections = [s for s in shared.get('sections', []) if s['kind'] in instrumental]
    notes=sorted(guitar.get('notes',[]),key=lambda n:n['start_tick'])
    ticks=[n['start_tick'] for n in notes]
    played=defaultdict(Counter)
    for chord in harmony:
        if chord.get('root_pc') is None or chord.get('name')=='N.C.':
            continue
        for note in notes[bisect_left(ticks,chord['start_tick']):bisect_left(ticks,chord['end_tick'])]:
            t=note['start_tick']
            if any(s['start_tick']<=t<s['end_tick'] for s in sections):
                key=(chord['root_pc'],chord['quality'],chord['bass_pc'],capo_at(guitar,t))
                played[key][int(note['string']),note['fret']]+=1
    for section in sections:
        for chord in harmony:
            start = max(section['start_tick'], chord['start_tick'])
            end = min(section['end_tick'], chord['end_tick'])
            if start >= end or chord.get('root_pc') is None or chord.get('name') == 'N.C.':
                continue
            boundaries = [start, *(c['start_tick'] for c in guitar['configuration'].get('capo_segments', [])
                                    if start < c['start_tick'] < end), end]
            for a,b in zip(boundaries,boundaries[1:]):
                i = bisect_left(onsets,a)
                if i == len(onsets) or onsets[i] >= b:
                    continue
                tick=onsets[i]
                capo=capo_at(guitar,tick)
                key=(chord['root_pc'], chord['quality'], chord['bass_pc'], capo)
                if key not in shapes:
                    root,quality,bass,_=key
                    frets=reference_grip(key,played[key])
                    simplified=False
                    if not frets:
                        # 复杂和弦可借用同根的常用手型；谱上明示为简化参考。
                        frets=partial_grip(chord,capo)
                        sounding=[TUNING[s]+capo+f for s,f in frets.items()]
                        expected={(root+i)%12 for i in CHORD_TYPES.get(quality,())}|{bass}
                        simplified=not sounding or {p%12 for p in sounding}!=expected or min(sounding)%12!=bass
                    info=grip_info(frets) if frets else None
                    shapes[key]=({**info, 'position':max(1,info['position']), 'frets':frets,
                                  'shape_name':diagram_name(chord,capo,True), 'sounding_name':chord['name'],
                                  'simplified':simplified,'capo':capo} if info else None)
                shape = shapes[key] or guitar.get('approved_guide_changes', {}).get(str(tick))
                if shape is not None:
                    intervals.append((tick,b,{**shape,'chord_id':chord['id']},section['kind']))

    spans=[]
    grips={}
    approved_groups=approved() or {}
    last_shape=None
    for start,end,chart,role in sorted(intervals,key=lambda r:(r[0],r[3]!='sung')):
        if end<=start:
            continue
        if spans and start<spans[-1]['end']:
            # 在段落边缘，以编好的实际唱段指法为准。
            if role!='sung' and spans[-1]['role']=='sung':
                start=spans[-1]['end']
                if start>=end:
                    continue
            else:
                spans[-1]['end']=start
                if spans[-1]['start']==start:
                    spans.pop()
        replacement=guitar.get('approved_guide_changes',{}).get(str(start))
        if replacement:
            chart={**chart,**replacement}
        frets={int(s):f for s,f in chart['frets'].items()}
        if approved_groups and not chart.get('simplified'):
            row=approved_groups.get(chord_key(chart['shape_name']), {}).get(tuple(frets.get(s,-1) for s in range(6,0,-1)))
            if row:
                chart={**chart, **approved_fingering(row)}
        signature=(chart['shape_name'],chart.get('capo',0),tuple(sorted(frets.items())),
                   bool(chart.get('simplified')),tuple(chart.get('barre') or ()))
        if signature not in templates:
            ident=str(len(templates)+1)
            drawing=draw_diagram({**chart,'display_id':'guide_'+ident,'draw_tick':0,'display_end_tick':1,
                                  'id':'guide_'+ident,'chord_id':chart['chord_id']},0.)
            templates[signature]=(ident,ET.tostring(drawing,encoding='unicode'))
            grips[ident]=dict(name=signature[0],frets=frets,barre=signature[4] or None,
                              **{k:chart[k] for k in ('fingers','finger_count') if k in chart})
        ident=templates[signature][0]
        interrupted = spans and any(a < start and spans[-1]['end'] < b for a,b in no_chord)
        spans.append(dict(start=start,end=end,shape=ident,chord=chart['chord_id'],role=role,
                          changed=signature!=last_shape or bool(interrupted)))
        last_shape=signature
    result = dict(version=1,templates={ident:svg for ident,svg in templates.values()},grips=grips,spans=spans)
    if opening_no_chord(project):
        result['opening_no_chord'] = True
    return result


if __name__=='__main__':
    import sys
    source, output=map(Path,sys.argv[1:])
    output.write_text(json.dumps(chart_library(json.loads(source.read_bytes())),ensure_ascii=False),'utf8')

