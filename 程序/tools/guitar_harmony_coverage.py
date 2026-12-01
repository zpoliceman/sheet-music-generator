"""独立核对稳定唱段实际发声的性质音，左手图里的未拨弦不算已发声。"""
from guitar_readable_arrangement import guitar_shared_view,measure_timeline
from accompaniment_analysis import SongClock

POLICY={'version':1,'scope':'actual_stable_vocal_harmony_windows',
    'perfect_fifth_optional':True,'source_bass_required':True,
    'diagram_only_tones_do_not_count':True,'minimum_overlap_ticks':120}

def assess(project):
    guitar=project['arrangements']['guitar'];notes=guitar['notes'];voice=project['accepted_vocal_project']
    clock=SongClock(voice);timeline=measure_timeline(voice);checked=[];unassessed=[]
    for chord in guitar_shared_view(project)['harmony']:
        a,b=chord['start_tick'],chord['end_tick']
        selected=[n for n in notes if n['start_tick']<b and n['end_tick']>a]
        if not any(n.get('stable_vocal_pattern_id') and a<=n['start_tick']<b for n in selected):
            unassessed.append({'chord_id':chord['id'],'reason':'outside_new_stable_vocal_scope'});continue
        required=(set(chord['pitch_classes'])-{(chord['root_pc']+7)%12})|{chord['bass_pc']}
        played={n['pitch_midi']%12 for n in selected if min(b,n['end_tick'])-max(a,n['start_tick'])>=min(120,b-a)}
        bars=[m['number'] for m in timeline if m['start_tick']<b and m['end_tick']>a]
        checked.append({'chord_id':chord['id'],'name':chord['name'],'start_tick':a,'end_tick':b,
            'start_seconds':clock.seconds(a),'end_seconds':clock.seconds(b),'measures':bars,
            'required_pitch_classes':sorted(required),'actual_pitch_classes':sorted(played),
            'missing_pitch_classes':sorted(required-played),'passed':required<=played,
            'actual_note_ids':[n['id'] for n in selected]})
    missing=[r for r in checked if not r['passed']]
    result = {'policy':POLICY,'passed':bool(checked) and not missing,'checked_windows':len(checked),
        'missing_windows':len(missing),'windows':checked,'outside_scope':unassessed,
        'musical_accuracy_verified':False,'other_requirements_verified':False}
    if guitar.get('applied_picking_reviews'):
        from reviewed_guitar_picking import verified_reviews
        by_id = {r['chord_id']:r for r in checked}
        for review in verified_reviews(project):
            row = by_id[review['chord_id']]
            row['heard_choice'] = review['choice']
            pc = review['extra']['pitch_midi'] % 12
            if review['choice'] in ('A','same','either') and pc in row['missing_pitch_classes']:
                row['accepted_omissions'] = [pc]
        result['unresolved_windows'] = sum(bool(set(row['missing_pitch_classes'])-set(row.get('accepted_omissions',[]))) for row in missing)
    return result

def notice(project):
    from beat_phase_alignment import display_measure
    vocal = project['accepted_vocal_project']
    report=project.get('guitar_harmony_coverage',{})
    missing=[r for r in report.get('windows',[]) if set(r['missing_pitch_classes'])-set(r.get('accepted_omissions',[]))]
    if not missing:return ''
    locations=[]
    for row in missing:
        bars=[display_measure(vocal,n) for n in row['measures']]
        where='第'+'至'.join(dict.fromkeys((bars[0], bars[-1])))+'小节'
        label=where+' '+row['name']
        if label not in locations:locations.append(label)
    accepted = '你已接受的省音另有记录。' if any(w.get('accepted_omissions') for w in report.get('windows',[])) else ''
    return '还有 '+str(len(missing))+' 段缺音待处理，包括'+ '、'.join(locations[:3])+'。'+accepted+'需要你判断的片段列在听审页。'


def source_candidates(project):
    """Compare the written chord with the local alternatives heard in the recording."""
    observations = project['shared_analysis'].get('harmony_windows', [])
    evidence = {}
    for chord in guitar_shared_view(project)['harmony']:
        common = set(chord['pitch_classes']) | {chord['bass_pc']}
        alternatives = set()
        covered_to = chord['start_tick']
        for window in observations:
            if window['end_tick'] <= chord['start_tick'] or window['start_tick'] >= chord['end_tick']:
                continue
            rows = window.get('candidates', [])
            if not rows or window.get('below_harmonic_analysis_energy_floor') or window['start_tick'] > covered_to:
                common.clear()
                break
            best = max(row['score'] for row in rows)
            for row in rows:
                # Same local margin that marks uncertain chords in accompaniment_analysis.
                if best - row['score'] >= .12:
                    continue
                common.intersection_update(row['pitch_classes'])
                if (row['root_pc'], row['quality']) != (chord['root_pc'], chord['quality']):
                    alternatives.add((row['root_pc'], row['quality']))
            covered_to = max(covered_to, window['end_tick'])
        if covered_to < chord['end_tick']:
            common.clear()
        evidence[chord['id']] = {'common_pitch_classes': sorted(common), 'alternatives': sorted(alternatives)}
    return evidence
