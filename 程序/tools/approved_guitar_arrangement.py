"""把默认伴奏放到个人选定的左手指型上。保留拨弦时间、时值与独立旋律。"""
from bisect import bisect_right
from collections import Counter, defaultdict
from copy import deepcopy
import hashlib
import json

from accompaniment_analysis import CHORD_TYPES, chord_name
from accompaniment_arrange import TUNING
from approved_guitar_grips import CONFIG, approved, approved_fingering, chord_key, require_printed
from guitar_capo import capo_at
from guitar_complete_grip_motion import locked_note_ids
from guitar_grip_library import fret_map
from guitar_pop_arrangement import arrange, locked
from guitar_pop_chords import SpanIndex
from guitar_song_form import source_digest
from guitar_variable_repeat import measure_timeline


def pick(chord, old, capo, notes, melody):
    groups = approved()
    original = tuple(old.get(s, -1) for s in range(6, 0, -1))
    if original in groups.get(chord, {}):
        return None
    root, quality, bass = chord
    before = set(CHORD_TYPES[quality])
    def harmony_cost(key):
        r, q, b = key
        after = set(CHORD_TYPES[q])
        pitches = {(r+i+capo) % 12 for i in after}
        # 保留三音性质，避免为补一个延伸音把大三改成小三。
        opposite = (3 in before and 4 in after) or (4 in before and 3 in after)
        support = sum(w for pc,w in melody.items() if pc in pitches) / max(1,sum(melody.values()))
        return (r != root, b != bass, opposite, len(before ^ after) - .9*support,
                len(after), q)
    target = chord if chord in groups else min(groups, key=harmony_cost)
    def effort(item):
        frets, row = item
        missing = sum(1 for n in notes if frets[6-n['string']] < 0)
        motion = sum(abs(frets[6-n['string']]-n['fret']) for n in notes if frets[6-n['string']] >= 0)
        return missing, motion, sum(a!=b for a,b in zip(frets, original)), row['priority'], row['id']
    return min(groups[target].items(),key=effort)[1]


def remap(notes, jobs, is_fixed):
    """在新按法上给每次原拨弦找弦位；同时检查先前延音和后续固定音。"""
    jobs = sorted(jobs, key=lambda j:j[0])
    starts = [a for a,b,c,row in jobs]
    fixed = defaultdict(list)
    pending = defaultdict(list)
    for n in notes:
        i = bisect_right(starts,n['start_tick'])-1
        if i>=0 and n['start_tick']<jobs[i][1] and not is_fixed(n):
            pending[n['start_tick']].append((n,*jobs[i][2:]))
        else:
            fixed[n['string']].append((n['start_tick'],n['end_tick']))
    ringing = {}
    for tick, group in sorted(pending.items()):
        best = None
        def assign(i, used, cost, choices):
            nonlocal best
            if best and cost>=best[0]:return
            if i==len(group):
                best=cost,choices
                return
            n,capo,row=group[i]
            for s,f in fret_map(row).items():
                if s in used or ringing.get(s,0)>tick:continue
                if any(a<n['end_tick'] and tick<b for a,b in fixed[s]):continue
                pitch=TUNING[s]+capo+f
                bass=n.get('role')=='bass' and pitch%12!=(row['bass_pc']+capo)%12
                delta=abs(s-n['string'])*10+abs(pitch-n['pitch_midi'])+int(bass)*24
                assign(i+1,used|{s},cost+delta,choices+[(s,f,pitch)])
        assign(0,set(),0,[])
        if best is None:
            raise ValueError(f'选定按法在 {tick} 无法同时保留拨弦数与延音')
        for (n,capo,row),(s,f,pitch) in zip(group,best[1]):
            n.update(string=s,fret=f,pitch_midi=pitch)
            if 'finger' in n:n['finger']=row['建议手指_按弦号'].get(str(s),0)
            ringing[s]=n['end_tick']


def revision_key(project):
    form=json.dumps(project.get('guitar_performance_edition'),sort_keys=True,separators=(',',':')).encode()
    return {'digest':source_digest(project),'form':hashlib.sha256(form).hexdigest(),
            'library':hashlib.sha256(CONFIG.read_bytes()).hexdigest()}


def _verify_authoritative_grips(project):
    from guitar_print_guides import chart_library

    guitar = project['arrangements']['guitar']
    form = project.get('guitar_performance_edition')
    bound = form and form.get('source') == source_digest(project)
    def active():
        if bound:
            for bar, measure in zip(measure_timeline(project), form['measures']):
                for entry in measure['grips']:
                    yield bar['start_tick'] + entry['at'], entry['grip']
        else:
            guide = chart_library(project)
            for span in guide['spans']:
                yield span['start'], guide['grips'][span['shape']]

    def verify(tick, grip):
        frets = {int(s): f for s, f in grip['frets'].items()}
        row = require_printed(grip['name'], [(s, frets.get(s, -1)) for s in range(6, 0, -1)], tick)
        if tuple(grip.get('barre') or ()) != tuple(row['横按'] or ()):
            raise ValueError(f'第 {tick} 刻的横按与已选指型不同')

    bad = []
    for tick, grip in active():
        try:
            verify(tick, grip)
        except ValueError:
            bad.append((tick, grip))
    if not bad:
        return False
    spans = [(m['start_tick'] + e['at'], m['start_tick'] + e['end_at'], e)
             for m in project['harmony_v2']['measures'] for e in m['events']]
    starts = [a for a, _, _ in spans]
    library = {row['id']: row for group in approved().values() for row in group.values()}
    guide_repairs = {}
    for tick, grip in bad:
        i = bisect_right(starts, tick) - 1
        if i < 0 or tick >= spans[i][1]:
            raise ValueError(f'第 {tick} 刻的印刷指型缺少对应的已核对和弦')
        event = spans[i][2]
        row = library[event['grip_id']]
        held = fret_map(row)
        info = approved_fingering(row)
        shape = dict(name=row['和弦名'], frets={str(s): f for s, f in held.items()})
        verify(tick, {**shape, **info})
        if bound:
            grip.update(shape, root=event['root_pc'], quality=event['quality'],
                        bass=event['bass_pc'], capo=event['capo'], low=max(held), **info)
        else:
            chart = {**info, **{key: event[key] for key in ('chord_id', 'sounding_name', 'grip_id',
                     'root_pc', 'quality', 'bass_pc', 'capo')}, 'shape_name': shape['name'],
                     'frets': shape['frets'], 'simplified': False, 'omitted_pitch_classes': []}
            guitar.setdefault('approved_guide_changes', {}).pop(str(tick), None)
            guide_repairs[tick] = chart
            for diagram in guitar['fingering_diagrams']:
                if diagram['start_tick'] == tick:
                    diagram.update(chart)
    if guide_repairs:
        # Restore a derived override only where the normal chart lookup actually needs one.
        # An unnecessary override would change the source digest even after a complete repair.
        natural = dict(active())
        for tick, chart in guide_repairs.items():
            shape = natural.get(tick, {})
            frets = {str(s): f for s, f in shape.get('frets', {}).items()}
            if (shape.get('name') != chart['shape_name'] or frets != chart['frets']
                    or tuple(shape.get('barre') or ()) != tuple(chart['barre'] or ())):
                guitar['approved_guide_changes'][str(tick)] = chart
    for tick, grip in active():
        verify(tick, grip)
    return True


def apply(project):
    selected = bool(project.get('right_hand_selection'))
    if project.get('harmony_v2') and not selected:
        return _verify_authoritative_grips(project)
    if approved() is None and selected:
        return False
    if approved() is None:
        return arrange(project)
    saved=project.get('approved_grip_revision')
    if saved and all(saved.get(k)==v for k,v in revision_key(project).items()):
        return False
    revised=False if selected else arrange(project)
    guitar=project['arrangements']['guitar'];notes=guitar['notes'];bars=measure_timeline(project)
    bar_starts=[b['start_tick'] for b in bars]
    melody=SpanIndex(n for n in project['accepted_vocal_project']['quantized_notes']
                     if n.get('pitch_midi') is not None and not n.get('grace'))
    locks=locked_note_ids(guitar);index=SpanIndex(notes);changes=[]
    def choose(a,b,label,frets,played,role):
        capo=capo_at(guitar,a)
        weight=Counter()
        for n in melody.between(a,b):
            weight[n['pitch_midi']%12]+=min(b,n['end_tick'])-max(a,n['start_tick'])
        row=pick(chord_key(label),{int(s):f for s,f in frets.items()},capo,played,weight)
        if row:
            changes.append(dict(bar=bisect_right(bar_starts,a),start=a,end=b,before=label,
                                after=row['和弦名'],id=row['id'],role=role))
        return row
    def chart_update(row,capo):
        held=fret_map(row);info=approved_fingering(row)
        r=(row['root_pc']+capo)%12;b=(row['bass_pc']+capo)%12;q=row['quality']
        return dict(**info,frets={str(s):f for s,f in held.items()},
                    root_pc=r,quality=q,bass_pc=b,shape_name=row['和弦名'],sounding_name=chord_name(r,q,b,{}),
                    capo=capo,simplified=False,omitted_pitch_classes=[])
    form=project.get('guitar_performance_edition')
    if form and form.get('source')==source_digest(project):
        from guitar_performing_score import verify_strings,coverage
        ms=form['measures'];shared={}
        for block in form['blocks']:
            for start in block['starts'][1:]:
                for off in range(block['length']):
                    lead=block['starts'][0]+off;rep=start+off
                    if ms[lead]==ms[rep]:shared[rep]=lead
        jobs=[]; flat=[];links=[]
        for i,m in enumerate(ms):
            start=bar_starts[i]
            for j,item in enumerate(m['grips']):
                a=start+item['at'];b=start+m['grips'][j+1]['at'] if j+1<len(m['grips']) else bars[i]['end_tick']
                g=item['grip'];played=[n for n in m['notes'] if a<=start+n['at']<b]
                row=choose(a,b,g['name'],g['frets'],played,'演奏表')
                if row:
                    c=capo_at(guitar,a);chart=chart_update(row,c)
                    g={**g,'root':chart['root_pc'],'quality':row['quality'],'bass':chart['bass_pc'],
                       'name':row['和弦名'],'capo':c,'frets':chart['frets'],'low':max(fret_map(row)),
                       **approved_fingering(row)}
                    item['grip']=g;jobs.append((a,b,c,row))
            for n in m['notes']:
                a=start+n['at']
                orig=next((v for v in index.between(a,a+1) if v['string']==n['string'] and v['start_tick']==a),{})
                flat.append(dict(start_tick=a,end_tick=a+n['length'],string=n['string'],fret=n['fret'],pitch_midi=n['pitch'],
                                 role=orig.get('role','harmony'),protected=(not m['editable'] or bool(orig and locked(orig,locks)))))
                links.append(n)
        remap(flat,jobs,lambda n:n['protected'])
        for n,src in zip(links,flat):n.update(string=src['string'],fret=src['fret'],pitch=src['pitch_midi'])
        for rep,lead in sorted(shared.items()):ms[rep]=deepcopy(ms[lead])
        verify_strings(form,bars,guitar);form['coverage']=coverage(form)
    else:
        from guitar_print_guides import chart_library
        guide=chart_library(project);jobs=[];overrides={}
        charts=guitar.get('fingering_diagrams',[])
        harmony=guitar.get('readable_harmony',[])
        for span in guide['spans']:
            a,b=span['start'],span['end'];g=guide['grips'][span['shape']]
            played=[n for n in index.between(a,b) if a<=n['start_tick']<b]
            row=choose(a,b,g['name'],g['frets'],played,span['role'])
            if not row:continue
            c=capo_at(guitar,a);chart=chart_update(row,c);overrides[str(a)]=chart
            jobs.append((a,b,c,row))
            for h in charts:
                if h['start_tick']==a and h['chord_id']==span['chord']:h.update(chart)
            for h in harmony:
                if h.get('id')==span['chord'] and a<=h['start_tick'] and h['end_tick']<=b:
                    r,q,low=chart['root_pc'],chart['quality'],chart['bass_pc']
                    h.update(root_pc=r,quality=q,bass_pc=low,identity=[r,q,low],name=chart['sounding_name'],
                             pitch_classes=sorted((r+i)%12 for i in CHORD_TYPES[q]),bass_is_inversion=r!=low)
        if jobs:
            remap(notes,jobs,lambda n:locked(n,locks) or bool(n.get('selection_action_id')))
            guitar.setdefault('approved_guide_changes',{}).update(overrides)
    if changes:
        project['approved_grip_revision']={**revision_key(project),'changes':changes}
    return revised or bool(changes)
