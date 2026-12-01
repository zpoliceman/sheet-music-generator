"""完整常用指型及其有明确模板的低音转位；不回退四弦简化图。"""
from copy import deepcopy
from functools import lru_cache
from accompaniment_analysis import chord_name,CHORD_TYPES
from accompaniment_arrange import grip_info,TUNING
from guitar_grip_library import load_library,fret_map

# 常见开放／E形／A形的标准主按法；不让少按几根弦的其它库项挤掉这些完整图。
PRIMARY_MAJOR=[[-1,3,2,0,1,0],[-1,4,6,6,6,4],[-1,-1,0,2,3,2],[-1,6,8,8,8,6],
    [0,2,2,1,0,0],[1,3,3,2,1,1],[2,4,4,3,2,2],[3,2,0,0,0,3],
    [4,6,6,5,4,4],[-1,0,2,2,2,0],[-1,1,3,3,3,1],[-1,2,4,4,4,2]]
PRIMARY_MINOR=[[-1,3,5,5,4,3],[-1,4,6,6,5,4],[-1,-1,0,2,3,1],[-1,6,8,8,7,6],
    [0,2,2,0,0,0],[1,3,3,1,1,1],[2,4,4,2,2,2],[3,5,5,3,3,3],
    [4,6,6,4,4,4],[-1,0,2,2,1,0],[-1,1,3,3,2,1],[-1,2,4,4,3,2]]
EXTRA_COMPLETE=[{'id':'complete_open_b_minor_seventh','root_pc':11,'quality':'m7','bass_pc':11,
    'frets_6_to_1':[-1,2,0,2,0,2],'tier':'complete_open_template','priority':0},
    {'id':'complete_open_csharp_dim','root_pc':1,'quality':'dim','bass_pc':1,
    'frets_6_to_1':[-1,4,2,0,2,0],'tier':'complete_open_template','priority':0},
    {'id':'complete_open_c_aug','root_pc':0,'quality':'aug','bass_pc':0,
    'frets_6_to_1':[-1,3,2,1,1,0],'tier':'complete_open_template','priority':0},
    {'id':'complete_open_e_aug','root_pc':4,'quality':'aug','bass_pc':4,
    'frets_6_to_1':[0,3,2,1,1,0],'tier':'complete_open_template','priority':0},
    {'id':'complete_closed_c_aug','root_pc':0,'quality':'aug','bass_pc':0,
    'frets_6_to_1':[-1,3,2,1,1,4],'tier':'complete_closed_template','priority':1},
    {'id':'complete_five_string_e_aug','root_pc':4,'quality':'aug','bass_pc':4,
    'frets_6_to_1':[0,-1,2,1,1,0],'tier':'complete_closed_template','priority':1}]

POLICY={'version':2,'name':'complete_common_shapes_without_partial_fallback',
        'maximum_fret':12,'all_chord_pitch_classes_in_held_shape':True,
        'partial_voicing_fallback_allowed':False,'section_uniform_plucking_required':True,
        'bass_inversions_from_bound_complete_template':True,
        'actual_character_coverage_before_fret_and_primary_preferences':True}

# C6 的低把位完整按法。第一种在常用 C 指型上把一弦改按 A；
# 第二种闷住重复的 C，四根弦分别弹 C、E、A、G。
COMPACT_SIXTHS = [
    {'id':'compact_c6_open','root_pc':0,'quality':'6','bass_pc':0,
     'frets_6_to_1':[-1,3,2,0,1,5],'tier':'complete_open_template','priority':0},
    {'id':'compact_c6_four_strings','root_pc':0,'quality':'6','bass_pc':0,
     'frets_6_to_1':[-1,3,2,2,-1,3],'tier':'complete_closed_template','priority':1}]


def complete_entry(entry):
    held=fret_map(entry)
    if len(held)<4 or (entry['tier']=='common_barre' and entry['quality'] in ('','m') and len(held)<5):return False
    actual={(TUNING[s]+f)%12 for s,f in held.items()}
    return actual=={(entry['root_pc']+i)%12 for i in CHORD_TYPES[entry['quality']]}|{entry['bass_pc']}


@lru_cache(maxsize=2048)
def full_entries(root,quality,bass,capo,compact=False):
    root=(root-capo)%12;bass=(bass-capo)%12
    entries=[]
    for source in [*load_library()['entries'],*EXTRA_COMPLETE,*(COMPACT_SIXTHS if compact else ())]:
        if source['quality']!=quality or not complete_entry(source):continue
        delta=(root-source['root_pc'])%12
        for shift in sorted({delta,delta-12}):
            held=fret_map(source)
            if any(f+shift<0 or f+shift>12 for f in held.values()):continue
            moved={**source,'root_pc':root,'bass_pc':(source['bass_pc']+shift)%12,
                'frets_6_to_1':[f+shift if f>=0 else -1 for f in source['frets_6_to_1']],
                'template_transpose':shift,'priority':source['priority']+int(shift!=0)}
            primary=(PRIMARY_MAJOR if quality=='' else PRIMARY_MINOR if quality=='m' else None)
            if primary is not None and moved['frets_6_to_1']==primary[root]:moved['priority']=-10
            if grip_info(fret_map(moved)) is not None:entries.append(moved)
    found=[]
    for entry in entries:
        if entry['bass_pc']==bass:found.append((entry,fret_map(entry),None));continue
        if entry['bass_pc']!=root or bass==root:continue
        base=fret_map(entry)
        for string in (6,5,4):
            for fret in range(13):
                if (TUNING[string]+fret)%12!=bass:continue
                held={s:f for s,f in base.items() if s<=string};held[string]=fret
                if len(held)<4:continue
                pitches={s:TUNING[s]+f for s,f in held.items()}
                if min(pitches.values())!=pitches[string]:continue
                if {p%12 for p in pitches.values()}!={(root+i)%12 for i in CHORD_TYPES[quality]}|{bass}:continue
                adaptation={'template_frets':entry['frets_6_to_1'],'bass_string':string,'bass_fret':fret}
                if grip_info(held) is not None:
                    found.append((entry,held,adaptation))
                if compact and len(held)>4:
                    for muted in held:
                        if muted==string or not any(s!=muted and p%12==pitches[muted]%12 for s,p in pitches.items()):continue
                        smaller={s:f for s,f in held.items() if s!=muted}
                        if grip_info(smaller) is not None:
                            found.append((entry,smaller,{**adaptation,'muted_duplicate_string':muted}))
    return tuple(found)


@lru_cache(maxsize=2048)
def song_grip(root, quality, bass, capo, compact=False):
    """先定左手，再选能在这个指型上弹的弦序。品位相对变调夹。"""
    primary = PRIMARY_MAJOR if quality == '' else PRIMARY_MINOR if quality == 'm' else None
    ordinary = primary[(root-capo) % 12] if primary else None
    def preference(row):
        entry, held, adaptation = row
        frets = [held.get(s, -1) for s in range(6, 0, -1)]
        base = adaptation['template_frets'] if adaptation else frets
        return (frets != ordinary, max(held.values()) > 4, base != ordinary,
                bool(entry.get('template_transpose')), entry['priority'], max(held.values()),
                sum(held.values()), tuple(frets))
    if compact:
        usual = song_grip(root, quality, bass, capo)
        if usual and max(dict(usual).values()) <= 4:
            return usual
    rows = full_entries(root, quality, bass, capo, compact)
    if not rows:
        return ()
    best = min(rows,key=lambda r:(max(r[1].values())>5, not {2,3}.issubset(r[1]),
                                  max(r[1].values()),preference(r))) if compact else min(rows,key=preference)
    return tuple(sorted(best[1].items()))


def fixed_grip_mode(configuration):
    if configuration.get('song_grips_version') != 1:
        return False
    return 'compact' if configuration.get('compact_song_grips') else True


def diagram_name(chord, capo, fixed):
    root, bass = (chord['root_pc']-capo) % 12, (chord['bass_pc']-capo) % 12
    name = chord_name(root, chord['quality'], bass, chord.get('key') or {})
    if fixed and '/' in name:
        # 根据指型的根音写三音、五音和七音。例如 D 的三音是 F♯，而原调的降号会把它印成 G♭。
        degree = {3:2, 4:2, 7:4, 10:6, 11:6}.get((bass-root) % 12)
        if degree is not None:
            letters = 'CDEFGAB'
            i = (letters.index(name[0])+degree) % 7
            accidental = {0:'', 1:'#', 11:'b'}.get((bass-(0,2,4,5,7,9,11)[i]) % 12)
            if accidental is not None:
                return name.split('/')[0]+'/'+letters[i]+accidental
    return name


def candidates(chord,capo,target_bass,upper_strings=(3,2,1),*,allow_omitted_plucked_tones=False,fixed_grip=False):
    required=set(chord['pitch_classes'])-{(int(chord['root_pc'])+7)%12}
    found=[];seen=set()
    identity = (int(chord['root_pc']), chord['quality'], int(chord['bass_pc']), capo)
    compact = fixed_grip == 'compact'
    preferred = dict(song_grip(*identity,compact)) if fixed_grip else None
    for entry,held,adaptation in full_entries(*identity,compact):
        if preferred is not None and held != preferred:continue
        if max(held.values())>12 or not set(upper_strings)<=set(held):continue
        pitches={s:TUNING[s]+capo+f for s,f in held.items()};bass=min(pitches,key=pitches.get)
        if bass not in (4,5,6) or pitches[bass]%12!=chord['bass_pc']:continue
        picked = {pitches[s]%12 for s in (bass,*upper_strings)}
        if not allow_omitted_plucked_tones and not required <= picked:continue
        signature=tuple(sorted(held.items()))
        if signature in seen:continue
        seen.add(signature);info=grip_info(held)
        if info is None:continue
        positive=[f for f in held.values() if f>0]
        shape={**info,'frets':{str(s):f for s,f in held.items()},'capo':capo,
            'position':1 if max(positive,default=0)<=4 else min(positive,default=1),
            'sounding_name':chord['name'],
            'shape_name':diagram_name(chord,capo,fixed_grip),
            'root_pc':chord['root_pc'],'quality':chord['quality'],'bass_pc':chord['bass_pc'],
            'simplified':False,'omitted_pitch_classes':[],'source':'complete_common_shape_v2',
            'common_grip_preference_version':2,'full_grip_template_id':entry['id'],
            'full_grip_template_transpose':entry.get('template_transpose',0),
            'common_grip_tier':entry['tier'],'full_grip_bass_adaptation':deepcopy(adaptation),
            'full_grip_upper_strings':list(upper_strings)}
        if allow_omitted_plucked_tones:
            shape['allow_omitted_plucked_tones'] = True
        if adaptation is None and not entry.get('template_transpose') and entry['id'].startswith('common_grip_'):shape['common_grip_id']=entry['id']
        primary=(PRIMARY_MAJOR if chord['quality']=='' else PRIMARY_MINOR if chord['quality']=='m' else None)
        canonical=primary is not None and [held.get(s,-1) for s in range(6,0,-1)]==primary[(chord['root_pc']-capo)%12]
        cost=(-1 if canonical else int(adaptation is not None)+int(entry.get('template_transpose',0)!=0),entry['priority'],sum(f>4 for f in held.values()),
            sum(max(0,f-4) for f in held.values()),abs(pitches[bass]-target_bass),info['finger_count'],-len(held),sum(held.values()))
        found.append((cost,shape,bass))
    return sorted(found,key=lambda x:x[0])[:24]


def validate_shape(chord,chart):
    if chart.get('common_grip_preference_version')!=2 or chart.get('simplified') or chart.get('omitted_pitch_classes'):
        return False
    frets={int(s):f for s,f in chart['frets'].items()};capo=chart['capo']
    pitches={s:TUNING[s]+capo+f for s,f in frets.items()}
    if not pitches or max(frets.values())>12 or grip_info(frets) is None:return False
    if {p%12 for p in pitches.values()}!=set(chord['pitch_classes'])|{chord['bass_pc']}:return False
    if min(pitches.values())%12!=chord['bass_pc']:return False
    upper=tuple(chart.get('full_grip_upper_strings',(3,2,1)))
    if not set(upper)<=set(frets):return False
    bass=min(pitches,key=pitches.get)
    if upper and not chart.get('allow_omitted_plucked_tones') and not (set(chord['pitch_classes'])-{(chord['root_pc']+7)%12})<={pitches[s]%12 for s in (bass,*upper)}:return False
    return any(held==frets and entry['id']==chart.get('full_grip_template_id')
        and entry.get('template_transpose',0)==chart.get('full_grip_template_transpose',0)
        and adaptation==chart.get('full_grip_bass_adaptation')
        for entry,held,adaptation in full_entries(chord['root_pc'],chord['quality'],chord['bass_pc'],capo,
            bool((chart.get('full_grip_bass_adaptation') or {}).get('muted_duplicate_string'))
            or chart.get('full_grip_template_id','').startswith('compact_')))


def complete_remaining_diagrams(guitar,vocal,harmony):
    """保护小节与器乐图也只能用完整按法；器乐单线段继续按实际品数记谱。"""
    from guitar_grip_policy import assess_grip
    from guitar_capo import capo_at
    diagrams=[]
    for old in guitar.get('fingering_diagrams',[]):
        if old.get('common_grip_preference_version')==2:
            diagrams.append(old);continue
        chord=next((c for c in harmony if c['id']==old.get('chord_id')),None)
        if chord is None:raise ValueError('完整指型缺少实际和弦：'+str(old.get('chord_id')))
        start,end=old['start_tick'],old['end_tick'];capo=capo_at(guitar,start);choices=[]
        fixed = fixed_grip_mode(guitar['configuration'])
        preferred = dict(song_grip(chord['root_pc'],chord['quality'],chord['bass_pc'],capo,fixed=='compact')) if fixed else None
        for entry,held,adaptation in full_entries(chord['root_pc'],chord['quality'],chord['bass_pc'],capo,fixed=='compact'):
            if fixed and held != preferred:continue
            probe={**entry,'frets_6_to_1':[held.get(s,-1) for s in range(6,0,-1)]}
            check=assess_grip(probe,guitar['notes'],start,end)
            if check['valid']:
                info=grip_info(held);positive=[f for f in held.values() if f>0]
                chart={**old,**info,'frets':{str(s):f for s,f in held.items()},'capo':capo,
                    'position':1 if max(positive,default=0)<=4 else min(positive,default=1),
                    'sounding_name':chord['name'],'shape_name':diagram_name(chord,capo,fixed),
                    'simplified':False,'omitted_pitch_classes':[],'source':'complete_common_shape_v2',
                    'common_grip_preference_version':2,'full_grip_template_id':entry['id'],
                    'full_grip_template_transpose':entry.get('template_transpose',0),
                    'full_grip_bass_adaptation':deepcopy(adaptation),'full_grip_upper_strings':[],
                    'compatibility':check}
                for field in ('common_grip_id','common_grip_fallback','ornament_source_quality','base_harmony_id'):chart.pop(field,None)
                if adaptation is None and not entry.get('template_transpose') and entry['id'].startswith('common_grip_'):chart['common_grip_id']=entry['id']
                primary=(PRIMARY_MAJOR if chord['quality']=='' else PRIMARY_MINOR if chord['quality']=='m' else None)
                canonical=primary is not None and [held.get(s,-1) for s in range(6,0,-1)]==primary[(chord['root_pc']-capo)%12]
                choices.append(((-1 if canonical else int(adaptation is not None)+int(entry.get('template_transpose',0)!=0),entry['priority'],sum(f>4 for f in held.values()),-check['match_ratio']),chart))
        if not choices:raise ValueError('保护／过门区间无可持握的完整按法：'+chord['name']+' tick '+str(start))
        diagrams.append(min(choices,key=lambda p:p[0])[1])
    guitar['fingering_diagrams']=diagrams
