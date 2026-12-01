"""新编配的常规三／七和弦偏好；旧计划未启用时沿用旧评分和按法。"""
from copy import deepcopy
import numpy as np
from accompaniment_analysis import CHORD_TYPES, chord_name
from score_export import PPQ

HARMONY_POLICY = {'version':1,'name':'ordinary_triads_and_sevenths_first',
    'minimum_character_chroma':.13,'minimum_character_peak_ratio':.55,
    'minimum_character_ticks':PPQ,'minimum_foundation_chroma':.055,
    'maximum_suspension_third_chroma':.12,'maximum_suspension_third_ratio':.55,
    'minimum_stable_melody_fraction':.5,'minimum_melody_overlap_fraction':.6,
    'minimum_melodic_character_chroma':.055,'minimum_character_bass_fraction':.6,
    'supported_character_bonus':.16,'stable_melodic_character_bonus':.35,'minimum_score_advantage':.10,
    'minimum_supported_span_fraction':.6,'raw_source_changed':False}
GRIP_POLICY = {'version':1,'name':'complete_common_guitar_grips_first',
    'retain_fixed_plucking_order':True,'maximum_fret':12,
    'full_common_shape_before_partial_shape':True,'held_notes_and_motion_checked':True}
BASES = {'sus2':('', 'm'),'sus4':('', 'm'),'7sus4':('7','m7'),
         'add9':('',),'madd9':('m',),'9':('7',),'maj9':('maj7',),'m9':('m7',),
         '6':('',),'m6':('m',)}
CHARACTER = {quality:(5 if 'sus4' in quality else 9 if quality in ('6','m6') else 2) for quality in BASES}


def harmony_policy(shared):
    value=shared.get('method',{}).get('common_chord_preference')
    if value is None:
        if shared.get('phrase_harmony_plan',{}).get('common_chord_preference'):
            raise ValueError('常规和弦偏好不能删除来源版本后降级。')
        return None
    if value!=HARMONY_POLICY or type(value.get('version')) is not int:
        raise ValueError('未知常规和弦选择规则。')
    return value


def enable_defaults(shared, guitar):
    from listening_reviews import for_recording
    if 'input_binding' in shared:
        reviews = for_recording(shared['input_binding']).get('chords')
        if reviews:
            shared.setdefault('method',{})['reviewed_chords'] = reviews
    shared.setdefault('method',{})['common_chord_preference']=deepcopy(HARMONY_POLICY)
    guitar.setdefault('configuration',{})['common_grip_preference_version']=2
    guitar['configuration']['complete_grip_motion_version']=1


def _compatible(a,b):
    if a['key']!=b['key']:
        return False
    x,y=a['bass'],b['bass']
    return not (x.sum()>.1 and y.sum()>.1 and int(x.argmax())!=int(y.argmax()))


def character_witness(rows,index,root,quality):
    """音级均相对该窗调性；短经过音和只有三音缺失都不足以升级。"""
    if quality not in BASES:
        return {'supported':False,'reason':'ordinary_quality'}
    pc=(root+CHARACTER[quality])%12
    thirds=((root+3)%12,(root+4)%12)
    third=(root+(3 if quality.startswith('m') and not quality.startswith('maj') else 4))%12
    def probe(row):
        chroma=row['chroma']; strength=float(chroma[pc]); peak=float(max(chroma))
        foundation=(float(chroma[root])>=HARMONY_POLICY['minimum_foundation_chroma'] or float(row['bass'][root])>=.45)
        suspended=quality in ('sus2','sus4','7sus4')
        third_strength=float(max(chroma[t] for t in thirds))
        clean=(third_strength<=HARMONY_POLICY['maximum_suspension_third_chroma']
               and third_strength<=strength*HARMONY_POLICY['maximum_suspension_third_ratio']) if suspended else float(chroma[third])>=.035
        acoustic=(strength>=HARMONY_POLICY['minimum_character_chroma']
                  and strength>=peak*HARMONY_POLICY['minimum_character_peak_ratio'])
        overlap=float(row.get('stable_voice_ticks',np.zeros(12))[pc])
        melodic=(float(row['stable_voice'][pc])>=HARMONY_POLICY['minimum_stable_melody_fraction']
                 and overlap>=(row['end_tick']-row['start_tick'])*HARMONY_POLICY['minimum_melody_overlap_fraction']
                 and strength>=HARMONY_POLICY['minimum_melodic_character_chroma'])
        low=(float(row['bass'][pc])>=HARMONY_POLICY['minimum_character_bass_fraction']
             and strength>=HARMONY_POLICY['minimum_melodic_character_chroma'])
        return bool(foundation and clean and (acoustic or melodic or low)),bool(melodic),bool(low)
    current,melodic,low=probe(rows[index])
    selected=[index] if current else []
    for direction in (-1,1):
        j=index+direction
        while current and 0<=j<len(rows) and abs(j-index)<=2:
            near=j-direction
            if not _compatible(rows[index],rows[j]) or not probe(rows[j])[0]:break
            if rows[min(j,near)]['end_tick']!=rows[max(j,near)]['start_tick']:break
            selected.append(j);j+=direction
    duration=sum(rows[j]['end_tick']-rows[j]['start_tick'] for j in selected)
    supported=current and duration>=HARMONY_POLICY['minimum_character_ticks']
    return {'supported':bool(supported),'relative_character_pc':pc,'character_interval':CHARACTER[quality],
        'observed_character_chroma':float(rows[index]['chroma'][pc]),'supported_ticks':duration,
        'stable_melody_supported':melodic,'distinct_bass_supported':low,
        'reason':'clear_sustained_character' if supported else 'no_clear_sustained_character',
        'correlated_observations_are_independent_votes':False}


def prefer_ordinary(rows,candidates,scores):
    result=scores.copy();lookup={item:i for i,item in enumerate(candidates)}
    for i,row in enumerate(rows):
        for j,(root,quality) in enumerate(candidates):
            if quality not in BASES:continue
            reference=max(scores[i,lookup[(root,q)]] for q in BASES[quality])
            witness=character_witness(rows,i,root,quality)
            bonus=HARMONY_POLICY['stable_melodic_character_bonus'] if witness['stable_melody_supported'] else HARMONY_POLICY['supported_character_bonus']
            proposed=float(scores[i,j])+bonus
            result[i,j]=(proposed if witness['supported'] and proposed>=reference+HARMONY_POLICY['minimum_score_advantage'] else -np.inf)
    return result


def source_triad_for_uncertain_seventh(shared, chord):
    base = {'m7': 'm', '7': '', 'maj7': ''}.get(chord['quality'])
    if base is None or not shared.get('method', {}).get('retain_source_triad_on_uncertain_seventh'):
        return None
    first, last = chord['start_tick'], chord['end_tick']
    root = chord['root_pc']
    if not any(h['start_tick'] <= first and h['end_tick'] >= last and h.get('name') != 'N.C.'
               and (h['root_pc'], h['quality'], h['bass_pc']) == (root, base, chord['bass_pc'])
               for h in shared['harmony']):
        return None
    covered_to = first
    for window in shared['harmony_windows']:
        if window['end_tick'] <= first or window['start_tick'] >= last:
            continue
        rows = window.get('candidates', [])
        if window.get('below_harmonic_analysis_energy_floor') or window['start_tick'] > covered_to or not rows:
            return None
        chroma = window.get('decoding_chroma', window.get('chroma'))
        if chroma is None or len(chroma) != 12 or max(chroma) <= 0:
            return None
        seventh = (root + CHORD_TYPES[chord['quality']][-1]) % 12
        if (chroma[seventh] >= HARMONY_POLICY['minimum_character_chroma']
                and chroma[seventh] >= max(chroma) * HARMONY_POLICY['minimum_character_peak_ratio']):
            return None
        by_quality = {r['quality']: r['score'] for r in rows if r['root_pc'] == root}
        if (base not in by_quality or chord['quality'] not in by_quality
                or max(r['score'] for r in rows) - by_quality[base] >= .12):
            return None
        covered_to = max(covered_to, window['end_tick'])
    return base if covered_to >= last else None


def normalize_guarded_chords(shared,vocal,chords,unit):
    """低音守卫可保留来源低音，但不能顺带免检原弱sus/add标签。"""
    from phrase_harmony_plan import phrase_evidence,candidate_scores
    from phrase_harmony_source import source_scores
    result=[];audit=[]
    for original in chords:
        item=deepcopy(original);quality=item['quality']
        if quality not in BASES or item.get('kind')=='preserved_insufficient_harmonic_evidence':
            result.append(item);continue
        rows=phrase_evidence(shared,vocal,item,unit)
        if not rows or not any(float(r['chroma'].sum())>.1 for r in rows):
            result.append(item);audit.append({'chord_id':item['id'],'status':'preserved_missing_evidence','requires_review':True});continue
        tonic=rows[0]['key']['tonic_pc'];root=(item['root_pc']-tonic)%12
        offered=[(root,q) for q in (*BASES[quality],quality)]
        raw=candidate_scores(rows,offered)
        if shared.get('method',{}).get('harmonic_source_quality',{}).get('version')==2:
            raw=source_scores(rows,offered,raw,ordinary_preference=True)
        selected=prefer_ordinary(rows,offered,raw)
        widths=np.asarray([r['end_tick']-r['start_tick'] for r in rows],dtype=float)
        witnesses=[character_witness(rows,i,root,quality) for i in range(len(rows))]
        fraction=float(sum(w for w,c in zip(widths,witnesses) if c['supported'])/max(1.,widths.sum()))
        special=len(offered)-1
        keep=(fraction>=HARMONY_POLICY['minimum_supported_span_fraction']
              and sum(widths[np.isfinite(selected[:,special])])>=widths.sum()*HARMONY_POLICY['minimum_supported_span_fraction'])
        chosen=quality if keep else offered[int(np.argmax(np.average(raw[:,:special],axis=0,weights=widths)))][1]
        if chosen!=quality:
            item.update(quality=chosen,pitch_classes=[(item['root_pc']+x)%12 for x in CHORD_TYPES[chosen]],
                name=chord_name(item['root_pc'],chosen,item['bass_pc'],item['key']),
                identity=[item['root_pc'],chosen,item['bass_pc']])
        audit.append({'chord_id':item['id'],'before_quality':quality,'chosen_quality':chosen,
            'supported_span_fraction':fraction,'character_checks':witnesses,
            'root_and_source_bass_preserved':True,'status':'distinctive_character_retained' if keep else 'ordinary_foundation_preferred'})
        result.append(item)
    reviews = shared.get('method', {}).get('reviewed_chords', [])
    if reviews:
        from accompaniment_analysis import SongClock
        review_clock = SongClock(vocal)
    for item in result:
        base = source_triad_for_uncertain_seventh(shared, item)
        confirmed = False
        for review in reviews:
            if ((item['root_pc'],item['bass_pc'],item['quality'])==(review['root'],review['bass'],review['from'])
                    and review['start']-.03 <= review_clock.seconds(item['start_tick'])
                    and review_clock.seconds(item['end_tick']) <= review['end']+.03):
                base = review['to']
                confirmed = review.get('confirmed_by_listener', False)
                break
        if base is None or item.get('kind') == 'preserved_insufficient_harmonic_evidence':
            continue
        root, bass = item['root_pc'], item['bass_pc']
        audit.append({'chord_id': item['id'], 'before_quality': item['quality'], 'chosen_quality': base,
                      'status': 'listener_confirmed_triad' if confirmed else 'source_triad_retained_without_decisive_seventh',
                      'requires_review': False, 'decision_source': 'listener' if confirmed else 'source_harmony'})
        item.update(quality=base, pitch_classes=[(root+i)%12 for i in CHORD_TYPES[base]],
                    name=chord_name(root, base, bass, item['key']), identity=[root,base,bass])
    return result,audit


def validate_harmony_preference(shared,vocal):
    policy=harmony_policy(shared)
    plan=shared.get('phrase_harmony_plan',{})
    if not policy:return
    if plan.get('common_chord_preference')!=policy:
        raise ValueError('常规和弦选择计划和来源规则不一致。')
    if vocal is None:return
    chords=[c for c in shared.get('arranged_harmony',[]) if c.get('phrase_id')]
    expected,_=normalize_guarded_chords(shared,vocal,chords,plan.get('unit_ticks',PPQ))
    if any(a['quality']!=b['quality'] for a,b in zip(chords,expected)):
        raise ValueError('sus/add或扩展和弦缺少明确特征音依据。')
