"""Compare three- and four-quarter groupings from source audio observations.

This is a source model comparison, not a certificate of musical correctness.
No titles, lyrics, previously generated notes, or human meter labels enter it.
"""
from copy import deepcopy
import numpy as np
from scipy.special import expit
from source_timing_decoder import _decode, POLICY as DECODER_POLICY

POLICY = {'version': 1, 'meters': [[3, 4], [4, 4]], 'window_seconds': 24,
          'minimum_score_margin_per_pulse': .08, 'minimum_window_margin': .035,
          'minimum_winning_window_fraction': .70, 'minimum_windows': 3,
          'minimum_downbeat_contrast': .10, 'minimum_source_contrast': .015,
          'compound_meter_or_other_units_not_certified': True}


def decode_candidate(arrays, nominal_period, count):
    if count not in (3, 4) or not np.isfinite(nominal_period) or nominal_period <= 0:
        raise ValueError('拍号候选或拍长无效。')
    raw_b=np.asarray(arrays['beat_logits'],float).reshape(-1)
    raw_d=np.asarray(arrays['downbeat_logits'],float).reshape(-1)
    if len(raw_b)<100 or raw_b.shape!=raw_d.shape or not np.all(np.isfinite(raw_b+raw_d)):
        raise ValueError('原声节拍观察缺失或无效。')
    beat=expit(raw_b);down=np.minimum(beat,expit(raw_d));fps=50
    nonbeat=np.clip(1-beat,1e-5,1.);ordinary=np.clip(beat-down,1e-5,1.)
    base=np.log(np.clip(beat,1e-5,1.)/nonbeat);weight=DECODER_POLICY['downbeat_log_odds_weight']
    emissions=np.repeat((base+weight*np.log(ordinary/np.clip(beat,1e-5,1.)))[:,None],count,axis=1)
    emissions[:,0]=base+weight*np.log(np.clip(down,1e-5,1.)/np.clip(beat,1e-5,1.))
    low,high=[nominal_period*fps*r for r in DECODER_POLICY['period_ratio_bounds']]
    periods=np.arange(max(2,int(np.floor(low))),int(np.ceil(high))+1)
    transition=DECODER_POLICY['tempo_transition_cost']*np.log(periods[:,None]/periods[None,:])**2
    observed=np.asarray(arrays.get('beats',[]),float)
    if len(observed)<16 or not np.all(np.isfinite(observed)) or np.any(np.diff(observed)<=0):
        raise ValueError('原声拍点不足或顺序无效。')
    times=np.arange(len(beat))/fps;first=observed[0]
    initial=(beat>=DECODER_POLICY['minimum_initial_beat_probability'])&(times>=max(0.,first-nominal_period))&(times<first+nominal_period*count)
    path,score=_decode(emissions,periods,transition,initial,int(periods.max()*count),np.full(len(beat),-1,np.int32),-1.)
    if len(path)<16:raise ValueError('连续拍号候选不足。')
    return {'policy':dict(DECODER_POLICY,meter_hypothesis_version=1,meter=[count,4]),
            'nominal_period_seconds':float(nominal_period),'meter':[count,4],
            'beats':[{'seconds':float(f/fps),'beat':int(b+1),'model_beat_probability':float(beat[f]),
                      'model_downbeat_probability':float(down[f]),'preceding_period_seconds':float(periods[p]/fps)} for f,b,p in path],
            'path_score':float(score),'status':'candidate_requires_original_audio_phase_validation'}


def contrast(values,strong,use):
    a=values[use&strong];b=values[use&~strong]
    return float(np.mean(a)-np.mean(b)) if len(a)>=3 and len(b)>=3 else None


def evaluate_clock(clock,arrays):
    beats=clock['beats'];seconds=np.array([b['seconds'] for b in beats]);strong=np.array([b['beat']==1 for b in beats])
    dp=np.array([b['model_downbeat_probability'] for b in beats]);rows=[]
    for start in np.arange(0.,seconds[-1],POLICY['window_seconds']):
        use=(seconds>=start)&(seconds<start+POLICY['window_seconds'])
        value=contrast(dp,strong,use)
        if value is not None:rows.append({'start_seconds':float(start),'end_seconds':float(min(seconds[-1],start+POLICY['window_seconds'])),'downbeat_contrast':value})
    source={}
    for role in ('accompaniment','bass','drums'):
        for feature in ('novelty','onset_low'):
            key=role+'_'+feature
            if key not in arrays or role+'_times' not in arrays:continue
            raw=np.asarray(arrays[key],float);positive=np.abs(raw[np.abs(raw)>1e-9])
            scale=float(np.percentile(positive,90)) if len(positive) else 0.
            if scale<1e-9:continue
            values=np.interp(seconds,arrays[role+'_times'],np.clip(raw/scale,0,3),left=0,right=0)
            source[key]=contrast(values,strong,np.ones(len(seconds),bool))
    return {'meter':clock['meter'],'score_per_pulse':clock['path_score']/len(beats),'pulse_count':len(beats),
            'downbeat_contrast':contrast(dp,strong,np.ones(len(seconds),bool)),'windows':rows,'source_contrasts':source}


def paired_windows(first, second, version):
    if version == 1:
        return list(zip(first, second))
    if version != 2:
        raise ValueError('无法识别拍号比较规则的版本。')
    by_start = {row['start_seconds']: row for row in second}
    return [(row, by_start[row['start_seconds']]) for row in first if row['start_seconds'] in by_start]


def compare_meters(arrays,nominal_period,version=2):
    clocks=[decode_candidate(arrays,nominal_period,n) for n in (3,4)]
    metrics=[evaluate_clock(c,arrays) for c in clocks];order=sorted(range(2),key=lambda i:-metrics[i]['score_per_pulse']);winner,other=[metrics[i] for i in order]
    paired=paired_windows(winner['windows'],other['windows'],version)
    wins=sum(a['downbeat_contrast']>b['downbeat_contrast']+POLICY['minimum_window_margin'] for a,b in paired)
    fraction=wins/max(1,len(paired));margin=winner['score_per_pulse']-other['score_per_pulse']
    # Harmonic-change and bass attacks are source evidence; correlated views are
    # reported separately and never counted as independent probability trials.
    source=winner['source_contrasts'];support=any((source.get(k) or 0)>POLICY['minimum_source_contrast'] for k in ('accompaniment_novelty','accompaniment_onset_low','bass_novelty','bass_onset_low'))
    issues=[]
    if margin<POLICY['minimum_score_margin_per_pulse']:issues.append('three_four_score_margin_insufficient')
    if len(paired)<POLICY['minimum_windows'] or fraction<POLICY['minimum_winning_window_fraction']:issues.append('three_four_local_windows_disagree')
    if (winner['downbeat_contrast'] or 0)<POLICY['minimum_downbeat_contrast']:issues.append('meter_downbeat_support_insufficient')
    if not support:issues.append('meter_source_accent_support_insufficient')
    return {'policy':dict(POLICY,version=version),'status':'selected' if not issues else 'needs_review',
            'selected_meter':winner['meter'] if not issues else None,'best_hypothesis':winner['meter'],
            'score_margin_per_pulse':margin,'winning_window_fraction':fraction,'issues':issues,
            'candidates':metrics,'clock':clocks[order[0]],'scope':'source_three_vs_four_comparison_not_all_possible_time_signatures'}


def apply_comparison(previous,arrays,version=2, *, coverage_tracks=None, legacy=False):
    result=deepcopy(previous);clock=result['effective_source_clock'];comparison=compare_meters(arrays,clock['nominal_period_seconds'],version)
    result['meter_hypotheses']=comparison
    if comparison['status']!='selected':
        result['issues'].append({'kind':'meter_hypothesis_unresolved','reasons':comparison['issues']})
        result.update(status='needs_review',downstream_timing_revision_allowed=False,review_clock_available=False)
        return result
    result['selected_meter']=comparison['selected_meter']
    if comparison['selected_meter']==[3,4]:
        # Four-phase warnings cannot certify or invalidate a three-phase clock.
        # Retain them as history, then retain only shared unit/coverage issues.
        result['joint_rhythm']['legacy_four_beat_issues']=deepcopy(result['issues'])
        if not legacy:
            from first_generation_meter import _coverage
            if not coverage_tracks:
                raise ValueError('三拍覆盖检查需要原曲分轨的有序音高和起音证据')
            old = result['coverage']
            result['joint_rhythm']['legacy_four_beat_coverage'] = old
            result['coverage'] = _coverage(comparison['clock']['beats'], arrays, coverage_tracks,
                                           old['full_audio_duration_seconds'], count=3)
        issues=deepcopy(result['coverage']['issues'])
        if result['notation_level']['status']!='selected':issues.append({'kind':'joint_pulse_unit_needs_review'})
        result.update(effective_source_clock=deepcopy(comparison['clock']),issues=issues,
                      status='passed' if not issues else 'needs_review',downstream_timing_revision_allowed=not issues,
                      review_clock_available=True,bar_first_beat={'status':'selected','issues':[], 'basis':'three_vs_four_source_model_and_acoustic_comparison'})
    return result


def require_meter_resolution(result):
    comparison=result.get('meter_hypotheses')
    if comparison and (comparison.get('status')!='selected' or not comparison.get('selected_meter')):
        raise ValueError('三拍和四拍尚未分清，停止生成正式曲谱；不能用默认四拍或待校对选项继续。')
