"""Prototype: bound long conflicting lyric windows using cached acoustic intervals.

Crop choices are only model inputs. Public word times always come from a fresh
TIFA prediction, with the original rejection policy and observed-note checks.
"""
from __future__ import annotations
import copy
import bisect
import gc
import math
import time
import traceback
from pathlib import Path

MAX_WINDOW_SECONDS = 24.0
MAX_WINDOWS = 12
MAX_TOTAL_CROP_SECONDS = 120.0
BATCH_SIZE = 4
CONTEXT_SECONDS = 0.35
LONG_SILENCE_SECONDS = 3.0


def pitched_notes(analysis):
    return sorted((note for note in analysis.get('notes', [])
                   if not note.get('is_rest') and note.get('pitch_midi', 0) > 0),
                  key=lambda note: note['start_seconds'])


def planning_notes(analysis):
    notes = [note for note in pitched_notes(analysis)
             if note.get('quality', {}).get('voiced_fraction', 1.0) >= 0.3]
    levels = sorted(note['quality']['rms_dbfs'] for note in notes
                    if note.get('quality', {}).get('rms_dbfs') is not None)
    floor = levels[int(0.8 * (len(levels) - 1))] - 18.0 if levels else -math.inf
    return [note for note in notes if note.get('quality', {}).get('rms_dbfs', floor) >= floor]


def strong_anchor(job):
    matches = job.get('matches', [])
    return bool(matches) and all(item.get('weighted_edit_ratio', 1.0) <= 0.30 for item in matches)


def overlapping(notes, start, end):
    return [note for note in notes if note['end_seconds'] > start and note['start_seconds'] < end]


def focused_english_boundary_jobs(plan,ids,reference,new_id,analysis,chars):
    segments=plan.get('recovery_anchor_segments')
    span=[j for j in plan['jobs'] if min(ids)<=j['job_id']<=max(ids)]
    if not segments or not chars or not any('english_continuous_phrase_joint_window' in j.get('warnings',[]) for j in span):return None
    timed=sorted((c for c in chars if c.get('start_seconds') is not None and c.get('end_seconds') is not None),key=lambda c:c['index'])
    pairs=[(a,b) for a,b in zip(timed,timed[1:]) if a.get('phrase_job_id') in ids and b.get('phrase_job_id') in ids
           and a.get('phrase_job_id')!=b.get('phrase_job_id') and
           (b['start_seconds']<a['start_seconds']-1e-7 or a['end_seconds']-b['start_seconds']>.08)]
    if not pairs:return None
    lines={c['line_index'] for pair in pairs for c in pair}
    actions=[a for a in plan.get('actions',[]) if a.get('kind')=='match' and a.get('weighted_edit_ratio',1.)<=.30]
    while True:
        expanded=lines|{i for a in actions if lines.intersection(a.get('lines',[a['line']])) for i in a.get('lines',[a['line']])}
        expanded=set(range(min(expanded),max(expanded)+1))
        if expanded==lines:break
        lines=expanded
    matched=[a for a in actions if lines.intersection(a.get('lines',[a['line']]))]
    if lines!={i for a in matched for i in a.get('lines',[a['line']])}:return None
    indices=sorted({i for a in matched for i in a['segments']})
    if not indices or any(not 0<=i<len(segments) for i in indices):return None
    # 同时带上相邻可靠文本句作有字的上下文，避免仅扩大音频后借用下一句声音。
    context_indices={min(indices)-1,max(indices)+1}
    context_matches=[a for a in actions if context_indices.intersection(a['segments'])]
    lines|={i for a in context_matches for i in a.get('lines',[a['line']])}
    lines=set(range(min(lines),max(lines)+1))
    matched=[a for a in actions if lines.intersection(a.get('lines',[a['line']]))]
    if lines!={i for a in matched for i in a.get('lines',[a['line']])}:return None
    indices=sorted({i for a in matched for i in a['segments']})
    # 先固定左右文本，再在同一裁剪预算内向前补足完整句段，不能扩完后另加超预算的句子。
    while min(indices)>0:
        earlier=[a for a in actions if min(indices)-1 in a['segments']]
        if not earlier:break
        proposed_lines=lines|{i for a in earlier for i in a.get('lines',[a['line']])}
        proposed_lines=set(range(min(proposed_lines),max(proposed_lines)+1))
        proposed_matches=[a for a in actions if proposed_lines.intersection(a.get('lines',[a['line']]))]
        if proposed_lines!={i for a in proposed_matches for i in a.get('lines',[a['line']])}:break
        proposed_indices=sorted({i for a in proposed_matches for i in a['segments']})
        if max(segments[i]['end_seconds'] for i in proposed_indices)-min(segments[i]['start_seconds'] for i in proposed_indices)+2*CONTEXT_SECONDS>MAX_WINDOW_SECONDS-.5:break
        if proposed_indices==indices:break
        lines=proposed_lines;matched=proposed_matches;indices=proposed_indices
    lower=float(reference['source'].get('offset_seconds',0.));upper=lower+reference['source']['duration_seconds']
    start=max(lower,min(segments[i]['start_seconds'] for i in indices)-CONTEXT_SECONDS)
    end=min(upper,max(segments[i]['end_seconds'] for i in indices)+CONTEXT_SECONDS)
    observed=overlapping(planning_notes(analysis),start,end)
    if not observed:return None
    start=max(lower,min(start,observed[0]['start_seconds']-CONTEXT_SECONDS))
    end=min(upper,max(end,observed[-1]['end_seconds']+CONTEXT_SECONDS))
    # 窗外可靠文本/音素已有归属时，输入音频也须服从归属；不能让新首字借用旧尾字的声音。
    selected=[c for c in chars if c['line_index'] in lines]
    first_index=min(c['index'] for c in selected);last_index=max(c['index'] for c in selected)
    previous=next((c for c in reversed(timed) if c['index']<first_index),None)
    following=next((c for c in timed if c['index']>last_index),None)
    owners=[]
    for character,side in ((previous,'left'),(following,'right')):
        if character is None:continue
        original=next((j for j in plan['jobs'] if j['job_id']==character.get('phrase_job_id')),None)
        if original is None or not strong_anchor(original) or not any(not p.get('skipped') and p['end_seconds']>p['start_seconds'] for p in character.get('phonemes',[])):continue
        if side=='left':start=max(start,character['end_seconds'])
        else:end=min(end,character['start_seconds'])
        owners.append({'side':side,'unchanged_character_index':character['index'],
            'public_interval_seconds':[character['start_seconds'],character['end_seconds']],
            'evidence':'unchanged_real_phonemes_and_strong_text_anchor'})
    if not 0<end-start<=MAX_WINDOW_SECONDS:return None
    return [{'job_id':new_id,'line_indices':sorted(lines),'reference_text':'\n'.join(reference['lines'][i] for i in sorted(lines)),
        'start_seconds':start,'end_seconds':end,'status':'candidate_window','original_job_ids':[j['job_id'] for j in span],
        'warnings':['cross_phrase_boundary_realignment','anchored_local_boundary_reprediction','alignment_recovery_requires_review'],
        'window_method':'real_tifa_anchored_local_english_boundary_recovery',
        'window_evidence':{'version':1,'strong_asr_segment_indices':indices,'conflicting_character_pairs':[[a['index'],b['index']] for a,b in pairs],
            'neighbouring_strong_text_included_in_prediction':True,
            'protected_outside_word_owners':owners,
            'retained_unselected_lines':sorted({i for j in span for i in j['line_indices']}-lines),
            'asr_times_used_only_for_model_input':True,'source_note_times_used_as_word_times':False}}]


def focused_phoneme_boundary(plan,ids,reference,new_id,analysis,chars):
    """实际冲突音素及其前后两秒的原词组成局部文本；不按字数均分长窗。"""
    if not chars:return None
    timed=[c for c in chars if c.get('start_seconds') is not None and c.get('end_seconds') is not None and c.get('phonemes')]
    pairs=[(a,b) for a,b in zip(timed,timed[1:]) if a.get('phrase_job_id')!=b.get('phrase_job_id')
        and a.get('phrase_job_id') in ids and b.get('phrase_job_id') in ids
        and (b['start_seconds']<a['start_seconds']-1e-7 or a['end_seconds']-b['start_seconds']>.08)]
    if not pairs:return None
    lower=min(c['start_seconds'] for pair in pairs for c in pair)-2.
    upper=max(c['end_seconds'] for pair in pairs for c in pair)+2.
    neighbors=[c for c in timed if c.get('phrase_job_id') in ids and c['end_seconds']>lower and c['start_seconds']<upper]
    if not neighbors:return None
    first,last=min(c['index'] for c in neighbors),max(c['index'] for c in neighbors)
    selected=[c for c in chars if first<=c['index']<=last]
    core=[c for c in selected if c.get('start_seconds') is not None and c.get('end_seconds') is not None]
    if not core:return None
    previous=next((c for c in reversed(timed) if c['index']<first),None)
    following=next((c for c in timed if c['index']>last),None)
    source_lower=float(reference['source'].get('offset_seconds',0.));source_upper=source_lower+reference['source']['duration_seconds']
    start=max(source_lower,min(c['start_seconds'] for c in core)-CONTEXT_SECONDS)
    end=min(source_upper,max(c['end_seconds'] for c in core)+CONTEXT_SECONDS)
    if previous:start=max(start,previous['end_seconds'])
    if following:end=min(end,following['start_seconds'])
    if not 0<end-start<=MAX_WINDOW_SECONDS:return None
    text=' '.join(c['text'] for c in selected);indices=[c['index'] for c in selected]
    return [dict(job_id=new_id,line_indices=sorted({c['line_index'] for c in selected}),
        recovery_character_indices=indices,recovery_reference_lines=[text],reference_text=text,
        start_seconds=start,end_seconds=end,status='candidate_window',warnings=['cross_phrase_boundary_realignment'],
        original_job_ids=list(ids),window_method='actual_conflicting_phonemes_and_temporal_original_word_context',
        recovery_evidence={'context_seconds_each_side':2.,'original_character_indices':indices,
            'previous_unchanged_character_index':previous['index'] if previous else None,
            'following_unchanged_character_index':following['index'] if following else None,
            'only_input_window_and_text_scope_changed':True,'old_word_times_not_adopted_as_new_times':True,
            'source_note_times_not_used_as_word_boundaries':True})]


def recovery_jobs(plan, ids, reference, new_id, analysis, chars=None):
    source_lower = float(reference['source'].get('offset_seconds', 0.0))
    source_upper = source_lower + float(reference['source']['duration_seconds'])
    if not math.isfinite(source_lower + source_upper) or source_upper <= source_lower:
        raise ValueError('恢复音源的全局起点或时长无效。')
    span = [job for job in plan['jobs'] if min(ids) <= job['job_id'] <= max(ids)]
    if not span or any(job['status'] != 'candidate_window' for job in span):
        raise ValueError('冲突字界跨未支持句窗，不能构造恢复时间。')
    low = max(source_lower, min(job['start_seconds'] for job in span))
    high = min(source_upper, max(job['end_seconds'] for job in span))
    lines = sorted({line for job in span for line in job['line_indices']})
    if high - low <= MAX_WINDOW_SECONDS:
        return [dict(job_id=new_id, line_indices=lines,
                     reference_text='\n'.join(reference['lines'][line] for line in lines),
                     start_seconds=low, end_seconds=high, status='candidate_window',
                     warnings=['cross_phrase_boundary_realignment'], original_job_ids=[job['job_id'] for job in span],
                     window_method='real_tifa_joint_boundary_recovery')]
    notes = planning_notes(analysis)
    focused=focused_english_boundary_jobs(plan,ids,reference,new_id,analysis,chars)
    if focused:return focused
    focused=focused_phoneme_boundary(plan,ids,reference,new_id,analysis,chars)
    if focused:return focused
    if not notes:
        raise ValueError('长冲突窗缺少原始有声音段，不能猜测有界句窗。')
    result = []
    for original in span:
        start = max(source_lower, original['start_seconds'])
        end = min(source_upper, original['end_seconds'])
        evidence = {'original_window_seconds': [start, end], 'strong_asr_text_anchor': strong_anchor(original)}
        if strong_anchor(original):
            observed = overlapping(notes, start, end)
            if not observed:
                raise ValueError('强文本锚句窗没有原始有声音段。')
            # Recover a syllable clipped by ASR padding without setting its time.
            start = max(source_lower, min(start, observed[0]['start_seconds'] - CONTEXT_SECONDS))
            end = min(source_upper, max(end, observed[-1]['end_seconds'] + CONTEXT_SECONDS))
            evidence.update(observed_first_note=observed[0]['id'], observed_last_note=observed[-1]['id'])
            if end-start>MAX_WINDOW_SECONDS:
                # 只减少模型输入的额外上下文，完整保留已观测首尾音；不裁音符，不填造字界。
                core_start=max(source_lower,observed[0]['start_seconds'])
                core_end=min(source_upper,observed[-1]['end_seconds'])
                spare=MAX_WINDOW_SECONDS-.002-(core_end-core_start)
                if spare>=0:
                    before=[start,end]
                    left=min(core_start-start,spare/2)
                    right=min(end-core_end,spare-left)
                    left=min(core_start-start,spare-right)
                    start=core_start-left;end=core_end+right
                    evidence.update(context_padding_budget={'proposed_window_seconds':before,
                        'retained_observed_core_seconds':[core_start,core_end],
                        'left_context_seconds':left,'right_context_seconds':right,
                        'only_model_input_context_reduced':True,'source_notes_trimmed':False})
        else:
            if 'asr_missing_line' not in original.get('warnings', []):
                raise ValueError('长冲突窗没有可保护的强文本锚或明确缺锚行，需复核。')
            following = next((job for job in plan['jobs']
                              if min(job['line_indices']) > max(original['line_indices']) and strong_anchor(job)), None)
            if following is None:
                raise ValueError('长缺锚窗缺少后续强文本锚，不能安全缩到末段。')
            following_notes = overlapping(notes, following['start_seconds'], following['end_seconds'])
            if not following_notes:
                raise ValueError('后续强文本锚没有实际首音，不能截取前一缺锚句窗。')
            following_entry = following_notes[0]['start_seconds']
            end = min(end, following_entry)
            observed = [note for note in overlapping(notes, start, end) if note['end_seconds'] <= following_entry + 1e-7]
            gaps = [(right['start_seconds'] - left['end_seconds'], index)
                    for index, (left, right) in enumerate(zip(observed, observed[1:]))]
            long_gaps = [(seconds, index) for seconds, index in gaps if seconds >= LONG_SILENCE_SECONDS]
            if not long_gaps:
                raise ValueError('长缺锚窗没有实际长静音，不能按文字数量硬拆。')
            gap_seconds, gap_index = max(long_gaps)
            tail = observed[gap_index + 1:]
            if not tail:
                raise ValueError('长静音之后没有完整有声音段。')
            start = max(start, tail[0]['start_seconds'] - CONTEXT_SECONDS)
            end = min(end, tail[-1]['end_seconds'] + CONTEXT_SECONDS)
            evidence.update(observed_silence_seconds=gap_seconds,
                            silence_after_note=observed[gap_index]['id'], observed_first_note=tail[0]['id'],
                            observed_last_note=tail[-1]['id'], following_strong_job_id=following['job_id'],
                            following_observed_entry_seconds=following_entry,
                            candidate_position_requires_review=True)
        if not 0.0 < end - start <= MAX_WINDOW_SECONDS:
            raise ValueError('声学支持的恢复窗仍超过24秒；保留原预测，不绕过上限。')
        result.append(dict(job_id=new_id + len(result), line_indices=list(original['line_indices']),
                           reference_text='\n'.join(reference['lines'][line] for line in original['line_indices']),
                           start_seconds=start, end_seconds=end, status='candidate_window',
                           warnings=['cross_phrase_boundary_realignment', 'bounded_acoustic_window_reprediction',
                                     'alignment_recovery_requires_review'], original_job_ids=[original['job_id']],
                           window_method='real_tifa_bounded_acoustic_boundary_recovery', window_evidence=evidence))
    return result


def validate_prediction(values, analysis, job):
    from word_note_alignment import note_cost, regions
    notes = pitched_notes(analysis)
    step = float(analysis.get('configuration', {}).get('frame_step_seconds', 0.0))
    frames = analysis.get('pitch_frames', [])
    f0_available = bool(frames) and math.isfinite(step) and step > 0
    voiced = [(float(frame['time_seconds']), float(frame['time_seconds']) + step)
              for frame in frames if f0_available and math.isfinite(float(frame.get('f0_hz', 0)))
              and float(frame.get('f0_hz', 0)) > 0 and not frame.get('unvoiced', False)]
    voiced.sort()
    voiced_starts = [interval[0] for interval in voiced]
    reports = []
    errors = []
    for value in values:
        start, end = value.get('start_seconds'), value.get('end_seconds')
        record = {'text': value['text'], 'index': value['index']}
        if start is None or end is None or not math.isfinite(start + end) or end <= start:
            errors.append(dict(record, reason='prediction_has_rejected_or_invalid_character'))
            continue
        if start < job['start_seconds'] - 0.02 or end > job['end_seconds'] + 0.02:
            errors.append(dict(record, reason='prediction_outside_actual_crop'))
            continue
        spans, actual = regions(value)
        nuclei = [(a, b) for a, b, _, role in spans if role == 'nucleus']
        nucleus_seconds = sum(b - a for a, b in nuclei)
        covered_seconds = sum(max(0.0, min(note['end_seconds'], b) - max(note['start_seconds'], a))
                              for a, b in nuclei for note in notes)
        finite = [note['id'] for note in notes if math.isfinite(note_cost(note, spans))]
        required_seconds = min(0.03, 0.5 * nucleus_seconds)
        f0_seconds = 0.0
        for a, b in nuclei:
            first = bisect.bisect_left(voiced_starts, a - step)
            last = bisect.bisect_left(voiced_starts, b)
            f0_seconds += sum(max(0.0, min(b, right) - max(a, left)) for left, right in voiced[first:last])
        note_supported = bool(actual and nucleus_seconds > 0 and finite
                              and covered_seconds + 1e-7 >= required_seconds)
        f0_supported = f0_available and f0_seconds + 1e-7 >= required_seconds
        supported = bool(note_supported and f0_supported)
        record.update(actual_phonemes=actual, nucleus_seconds=nucleus_seconds,
                      nucleus_overlap_with_original_notes_seconds=covered_seconds,
                      source_f0_frames_available=f0_available, nucleus_overlap_with_voiced_f0_seconds=f0_seconds,
                      minimum_required_observed_nucleus_seconds=required_seconds,
                      finite_original_note_candidates=finite, passed=supported)
        reports.append(record)
        if not supported:
            reason = ('prediction_lacks_observed_nucleus_or_note_support' if not note_supported
                      else 'prediction_nucleus_lacks_cached_voiced_f0_support')
            errors.append(dict(record, reason=reason))
    if len(values) == 0:
        errors.append({'reason': 'no_predicted_characters'})
    return {'passed': not errors, 'all_characters_supported': not errors, 'errors': errors, 'characters': reports,
            'times_manually_shifted': False, 'candidate_margin_widened': False,
            'character_rejection_threshold_changed': False}


def filter_supported_prediction(values, analysis, job):
    """Keep every word; expose no time for a word lacking the original evidence."""
    support = validate_prediction(values, analysis, job)
    reasons = {}
    for error in support['errors']:
        reasons.setdefault(error.get('index'), []).append(error.get('reason', 'unsupported_prediction'))
    filtered = copy.deepcopy(values)
    rejected = []
    for value in filtered:
        failures = reasons.get(value['index'], [])
        if not failures:
            continue
        if value.get('start_seconds') is not None:
            value['candidate_start_seconds'] = value['start_seconds']
            value['candidate_end_seconds'] = value['end_seconds']
        value.update(start_seconds=None, end_seconds=None, method='tifa_recovery_acoustic_support_rejected')
        value['recovery_rejection_reasons'] = failures
        value['warnings'] = list(dict.fromkeys(value.get('warnings', []) + failures
            + ['recovery_word_unlocated_original_text_retained', 'unmapped_lyric_retained_without_fabricated_time']))
        rejected.append({'index': value['index'], 'text': value['text'], 'reasons': failures,
                         'candidate_start_seconds': value.get('candidate_start_seconds'),
                         'candidate_end_seconds': value.get('candidate_end_seconds')})
    supported_count = sum(value.get('start_seconds') is not None and value.get('end_seconds') is not None for value in filtered)
    support.update(supported_character_count=supported_count, unlocated_character_count=len(filtered) - supported_count,
                   rejected_characters=rejected, partial_draft_candidate=0 < supported_count < len(filtered),
                   partial_draft_accepted=False, draft_accepted=False)
    return filtered, support


def isolated_recovery_job(original, reference, analysis, new_id, chars=None, require_missing_edge_support=True):
    """Retry a rejected word only when the cached crop cuts an observed note."""
    source_lower = float(reference['source'].get('offset_seconds', 0.0))
    source_upper = source_lower + float(reference['source']['duration_seconds'])
    previous = following = None
    if chars:
        selected = [char for char in chars if char['line_index'] in original['line_indices']]
        first_index, last_index = min(char['index'] for char in selected), max(char['index'] for char in selected)
        previous = next((char for char in reversed(chars) if char['index'] < first_index
                         and char.get('start_seconds') is not None and char.get('end_seconds') is not None), None)
        following = next((char for char in chars if char['index'] > last_index
                          and char.get('start_seconds') is not None and char.get('end_seconds') is not None), None)
        if previous:
            source_lower = max(source_lower, previous['end_seconds'])
        if following:
            source_upper = min(source_upper, following['start_seconds'])
    notes = overlapping(planning_notes(analysis), original['start_seconds'], original['end_seconds'])
    # A note already inside the adjacent located text cannot prove missing text
    # belongs to this window. Do not expand across that established text.
    notes = [note for note in notes if note['start_seconds'] >= source_lower - 1e-7
             and note['end_seconds'] <= source_upper + 1e-7]
    if not notes:
        return None
    clipped_left = notes[0]['start_seconds'] < original['start_seconds'] - 1e-6
    clipped_right = notes[-1]['end_seconds'] > original['end_seconds'] + 1e-6
    if not clipped_left and not clipped_right:
        return None
    associations = []
    if require_missing_edge_support:
        from word_note_alignment import PARAMETERS
        edge_notes = ([notes[0]] if clipped_left else []) + ([notes[-1]] if clipped_right else [])
        for char in chars or []:
            if char['line_index'] not in original['line_indices'] or explicitly_unlocated_competition(char):
                continue
            if char.get('start_seconds') is not None and char.get('end_seconds') is not None:
                continue
            intervals = []
            a, b = char.get('candidate_start_seconds'), char.get('candidate_end_seconds')
            if isinstance(a, (int, float)) and isinstance(b, (int, float)) and math.isfinite(a + b) and b > a:
                intervals.append((a, b))
            intervals.extend((phone['start_seconds'], phone['end_seconds']) for phone in char.get('phonemes', [])
                             if not phone.get('skipped') and phone['end_seconds'] > phone['start_seconds'])
            for a, b in intervals:
                for note in edge_notes:
                    gap = max(a - note['end_seconds'], note['start_seconds'] - b, 0.0)
                    if gap <= PARAMETERS['candidate_margin_seconds']:
                        associations.append({'character_index': char['index'], 'candidate_interval_seconds': [a, b],
                                             'clipped_source_note_id': note['id'], 'gap_seconds': gap,
                                             'existing_candidate_margin_seconds': PARAMETERS['candidate_margin_seconds']})
        if not associations:
            return None
    start = max(source_lower, min(original['start_seconds'], notes[0]['start_seconds'] - CONTEXT_SECONDS))
    end = min(source_upper, max(original['end_seconds'], notes[-1]['end_seconds'] + CONTEXT_SECONDS))
    if not 0.0 < end - start <= MAX_WINDOW_SECONDS:
        raise ValueError('孤立缺字的声学支持裁剪仍超过24秒，不能强拆字界。')
    return dict(job_id=new_id, line_indices=list(original['line_indices']),
                reference_text='\n'.join(reference['lines'][line] for line in original['line_indices']),
                start_seconds=start, end_seconds=end, status='candidate_window',
                warnings=['observed_note_clipped_at_phrase_crop', 'bounded_acoustic_window_reprediction',
                          'alignment_recovery_requires_review'], original_job_ids=[original['job_id']],
                window_method='real_tifa_isolated_clipped_word_recovery',
                window_evidence={'original_window_seconds': [original['start_seconds'], original['end_seconds']],
                                 'observed_first_note': notes[0]['id'], 'observed_last_note': notes[-1]['id'],
                                 'observed_first_note_seconds': notes[0]['start_seconds'],
                                 'observed_last_note_seconds': notes[-1]['end_seconds'],
                                 'left_crop_cuts_observed_note': clipped_left,
                                 'right_crop_cuts_observed_note': clipped_right,
                                 'unchanged_previous_character_index': previous['index'] if previous else None,
                                 'unchanged_next_character_index': following['index'] if following else None,
                                 'allowed_context_seconds': [source_lower, source_upper],
                                 'requires_missing_character_edge_association': require_missing_edge_support,
                                 'missing_character_edge_associations': associations,
                                 'candidate_position_requires_review': True})


def explicitly_unlocated_competition(char):
    return (char.get('recovery_scope') == 'embedded_lyric_competition'
            or char.get('unlocated_reason') == 'embedded_lyric_competition'
            or char.get('method') == 'embedded_lyric_competition_unlocated')


def prior_recovery_usage(reports):
    recovered = [detail for detail in reports if detail.get('embedded_context_recovery')
                 or detail.get('boundary_recovery') or detail.get('recovery_kind')]
    return {'windows': len(recovered), 'crop_seconds': sum(float(detail['crop']['duration_seconds']) for detail in recovered)}


def plan_recovery(chars, plan, reference, analysis, new_id, prior_usage=None):
    from lyrics_boundary_recovery import conflicting_groups
    planned = []
    group_lines = []
    covered_lines = set()
    original_ids = {job['job_id'] for job in plan['jobs']}
    origins = {}
    for char in chars:
        identity = char.get('phrase_job_id')
        if identity is None:
            continue
        known = {identity} if identity in original_ids else set(char.get('recovery_original_job_ids', []))
        if not known and char.get('embedded_lyric_original'):
            old = char['embedded_lyric_original'].get('phrase_job_id')
            if old in original_ids:
                known = {old}
        origins.setdefault(identity, set()).update(known)
    mapped_groups = []
    for identities in conflicting_groups(chars):
        if any(not origins.get(identity) for identity in identities):
            raise ValueError('新预测的冲突字界缺少原始句窗映射，不能按新编号猜测原句窗。')
        ids = sorted(set().union(*(origins[identity] for identity in identities)))
        selected_lines = {line for job in plan['jobs'] if min(ids) <= job['job_id'] <= max(ids) for line in job['line_indices']}
        if any(explicitly_unlocated_competition(char) and char['line_index'] in selected_lines for char in chars):
            raise ValueError('括号正文恢复后仍有相邻字界冲突，不能重新串接已明确待定位的竞争文字。')
        linked = [group for group in mapped_groups if set(group).intersection(ids)]
        for group in linked:
            ids = sorted(set(ids).union(group))
            mapped_groups.remove(group)
        mapped_groups.append(ids)
    for ids in mapped_groups:
        jobs = recovery_jobs(plan, ids, reference, new_id, analysis,chars)
        for job in jobs:
            job['recovery_adoption_mode'] = 'required_cross_window_conflict'
        planned.extend(jobs)
        lines = sorted({line for job in jobs for line in job['line_indices']})
        group_lines.append({'original_job_ids': ids, 'line_indices': lines, 'reason': 'cross_window_conflict',
                            'new_job_ids': [job['job_id'] for job in jobs]})
        covered_lines.update(lines)
        new_id += len(jobs)
    untimed_lines = {char['line_index'] for char in chars if not explicitly_unlocated_competition(char)
                     and (char.get('start_seconds') is None or char.get('end_seconds') is None)}
    not_retried = []
    for original in plan['jobs']:
        lines = set(original['line_indices'])
        if original['status'] != 'candidate_window' or not lines.intersection(untimed_lines) or lines.intersection(covered_lines):
            continue
        job = isolated_recovery_job(original, reference, analysis, new_id, chars)
        if job is None:
            not_retried.append({'original_job_id': original['job_id'], 'line_indices': original['line_indices'],
                                'reason': 'no_local_missing_character_evidence_at_a_clipped_note_within_unmodified_context'})
            continue
        planned.append(job)
        job['recovery_adoption_mode'] = 'optional_isolated_missing_character'
        group_lines.append({'original_job_ids': [original['job_id']], 'line_indices': original['line_indices'],
                            'reason': 'isolated_rejected_character_at_observed_crop_edge', 'new_job_ids': [job['job_id']]})
        covered_lines.update(lines)
        new_id += 1
    for original in plan['jobs']:
        lines = set(original['line_indices'])
        if original['status'] != 'candidate_window' or lines.intersection(covered_lines):
            continue
        local_chars = [char for char in chars if char['line_index'] in lines]
        if any(explicitly_unlocated_competition(char) for char in local_chars):
            continue
        original_path = monotonic_group_support(local_chars, analysis)
        if original_path['passed']:
            continue
        job = isolated_recovery_job(original, reference, analysis, new_id, chars, require_missing_edge_support=False)
        if job is None:
            not_retried.append({'original_job_id': original['job_id'], 'line_indices': original['line_indices'],
                                'reason': 'original_word_path_failed_without_an_observed_clipped_note'})
            continue
        job.update(recovery_adoption_mode='required_existing_word_path_failure',
                   window_method='real_tifa_clipped_existing_word_path_recovery',
                   original_word_path_check=original_path)
        job['warnings'].append('existing_word_path_failed_at_observed_crop_edge')
        planned.append(job)
        group_lines.append({'original_job_ids': [original['job_id']], 'line_indices': original['line_indices'],
                            'reason': 'existing_word_path_failed_at_observed_crop_edge', 'new_job_ids': [job['job_id']]})
        covered_lines.update(lines)
        new_id += 1
    total = sum(job['end_seconds'] - job['start_seconds'] for job in planned)
    prior_usage = prior_usage or {'windows': 0, 'crop_seconds': 0.0}
    if len(planned) + prior_usage['windows'] > MAX_WINDOWS or total + prior_usage['crop_seconds'] > MAX_TOTAL_CROP_SECONDS + 1e-7:
        raise ValueError('歌词恢复超过最多12窗或累计120秒真实裁剪预算，已保留原预测待复核。')
    return planned, group_lines, {'planned_windows': len(planned), 'planned_total_crop_seconds': total,
                                  'max_window_seconds': MAX_WINDOW_SECONDS, 'max_total_crop_seconds': MAX_TOTAL_CROP_SECONDS,
                                  'maximum_predictions': MAX_WINDOWS, 'windows_per_batch': BATCH_SIZE,
                                  'prior_recovery_windows': prior_usage['windows'],
                                  'prior_recovery_crop_seconds': prior_usage['crop_seconds'],
                                  'combined_planned_crop_seconds': total + prior_usage['crop_seconds'],
                                  'isolated_windows_not_retried': not_retried,
                                  'candidate_positions_confirmed': False}


def monotonic_group_support(characters, analysis):
    """Use the existing full lyric path solver on the cached original segments."""
    from english_lyrics import align_multilingual_notes
    from word_note_alignment import PARAMETERS
    margin = PARAMETERS['candidate_margin_seconds']
    valid = [character for character in characters if character.get('start_seconds') is not None
             and character.get('end_seconds') is not None]
    unlocated = [character['index'] for character in characters if character not in valid]
    if not valid:
        return {'passed': False, 'error': 'The recovery group has no supported characters',
                'unlocated_character_indices': unlocated}
    first = min(character['start_seconds'] for character in valid)
    last = max(character['end_seconds'] for character in valid)
    notes = overlapping(pitched_notes(analysis), first - margin, last + margin)
    try:
        pieces, aligned, issues = align_multilingual_notes(copy.deepcopy(notes),
            {'source': copy.deepcopy(analysis['source']), 'characters': copy.deepcopy(valid)}, analysis)
        owners = {piece['lyric_index'] for piece in pieces if piece.get('lyric_index') is not None}
        expected = {character['index'] for character in valid}
        assert owners == expected, 'Not every original character has a monotonic owner'
        return {'passed': True, 'source_note_count': len(notes), 'aligned_piece_count': len(pieces),
                'character_indices': sorted(expected), 'review_issue_count': len(issues),
                'unlocated_character_indices': unlocated, 'complete_original_text_count': len(characters),
                'solver': 'existing_align_multilingual_notes', 'thresholds_changed': False,
                'scope': 'cached_original_note_intervals_without_acoustic_core_resegmentation'}
    except Exception as error:
        return {'passed': False, 'error': str(error), 'traceback': traceback.format_exc(),
                'source_note_count': len(notes), 'solver': 'existing_align_multilingual_notes',
                'unlocated_character_indices': unlocated,
                'thresholds_changed': False,
                'scope': 'cached_original_note_intervals_without_acoustic_core_resegmentation'}


def cross_window_pairs(chars):
    timed = sorted((char for char in chars if char.get('start_seconds') is not None and char.get('end_seconds') is not None),
                   key=lambda char: char['index'])
    return {(left['index'], right['index']) for left, right in zip(timed, timed[1:])
            if left.get('phrase_job_id') != right.get('phrase_job_id')
            and (right['start_seconds'] < left['start_seconds'] - 1e-7
                 or left['end_seconds'] - right['start_seconds'] > 0.08)}


def prepare_candidate_adoption(original, job, accepted, analysis):
    """Optional retries must preserve a usable original draft transactionally."""
    trial = copy.deepcopy(original)
    selected_indices=set(job.get('recovery_character_indices',[]))
    destinations = [char for char in trial if char['index'] in selected_indices] if selected_indices else [char for char in trial if char['line_index'] in job['line_indices']]
    if [char['text'] for char in destinations] != [value['text'] for value in accepted]:
        raise ValueError('恢复接纳检查发现原文序列改变。')
    old_by_index = {char['index']: char for char in original}
    for destination, value in zip(destinations, accepted):
        identity, line = destination['index'], destination['line_index']
        destination.update(value)
        destination.update(index=identity, line_index=line, phrase_job_id=job['job_id'],
                           recovery_original_job_ids=list(job['original_job_ids']),
                           group_id=f"bounded_boundary_{job['job_id']:03d}_{value.get('group_id')}",
                           alignment_scope='bounded_acoustic_boundary_recovery',
                           warnings=list(dict.fromkeys(value['warnings'] + job['warnings'])),
                           method='tifa_bounded_acoustic_phrase_texts_tier' if value['start_seconds'] is not None else value['method'])
    optional = job.get('recovery_adoption_mode') == 'optional_isolated_missing_character'
    evidence = {'attempt_accepted': True, 'optional_retry': optional,
                'reason': 'pending_required_original_group_checks' if not optional else 'candidate_checked_against_unchanged_context'}
    if selected_indices:
        retained=[];retention=[]
        for char in list(destinations):
            old=old_by_index[char['index']]
            if char.get('start_seconds') is not None or old.get('start_seconds') is None:continue
            supported,proof=filter_supported_prediction([copy.deepcopy(old)],analysis,job)
            if supported[0].get('start_seconds') is None:
                retention.append({'index':char['index'],'retained':False,'reason':'original_prediction_lacks_same_acoustic_support'})
                continue
            candidate=copy.deepcopy(trial)
            candidate[next(i for i,c in enumerate(candidate) if c['index']==old['index'])]=copy.deepcopy(old)
            timed=[c for c in candidate if c.get('start_seconds') is not None and c.get('end_seconds') is not None]
            conflicting=any(old['index'] in (a['index'],b['index']) and
                (b['start_seconds']<a['start_seconds']-1e-7 or a['end_seconds']-b['start_seconds']>.08)
                for a,b in zip(timed,timed[1:]))
            if conflicting:
                retention.append({'index':char['index'],'retained':False,'reason':'original_prediction_still_contests_neighbor'})
                continue
            trial=candidate;retained.append(old['index'])
            retention.append({'index':old['index'],'retained':True,'original_record_exactly_preserved':True,'acoustic_support':proof})
        evidence.update(retained_supported_original_indices=retained,original_retention_checks=retention)
    if not optional:
        return trial, evidence
    demoted = [char['index'] for char in destinations if old_by_index[char['index']].get('start_seconds') is not None
               and char.get('start_seconds') is None]
    recovered = [char['index'] for char in destinations if old_by_index[char['index']].get('start_seconds') is None
                 and char.get('start_seconds') is not None]
    introduced = cross_window_pairs(trial) - cross_window_pairs(original)
    evidence.update(previously_located_characters_demoted=demoted, newly_located_character_indices=recovered,
                    introduced_cross_window_pairs=[list(pair) for pair in sorted(introduced)])
    reason = None
    if not any(char.get('start_seconds') is not None for char in destinations):
        reason = 'optional_candidate_has_no_supported_characters'
    elif demoted:
        reason = 'optional_candidate_demotes_previously_located_characters'
    elif introduced:
        reason = 'optional_candidate_introduces_cross_window_conflict'
    elif not recovered:
        reason = 'optional_candidate_did_not_locate_any_originally_missing_character'
    else:
        first, last = destinations[0]['index'], destinations[-1]['index']
        previous = next((char for char in reversed(original) if char['index'] < first and char.get('start_seconds') is not None), None)
        following = next((char for char in original if char['index'] > last and char.get('start_seconds') is not None), None)
        context = ([previous] if previous else []) + destinations + ([following] if following else [])
        path = monotonic_group_support(context, analysis)
        evidence['unchanged_adjacent_character_path'] = path
        if not path['passed']:
            reason = 'optional_candidate_fails_original_adjacent_monotonic_path'
    if reason:
        evidence.update(attempt_accepted=False, reason=reason, original_draft_retained=True)
        return copy.deepcopy(original), evidence
    return trial, evidence


def recover_bounded_groups(chars, plan, reference, output, phrase_reports, aligner, rejector, analysis, *, word_anchor=None):
    from lyrics_boundary_recovery import conflicting_groups
    from lyrics_transcribe import file_sha256, save_json
    from workspace_location import local_path
    import soundfile as sf
    import torch
    groups = conflicting_groups(chars)
    result = copy.deepcopy(chars)
    reports = list(phrase_reports)
    source = reference['source']
    if analysis.get('source', {}).get('sha256') != source['sha256']:
        raise ValueError('有界字界恢复的音符分析来源摘要不一致。')
    if abs(float(analysis['source'].get('offset_seconds', 0.0)) - float(source.get('offset_seconds', 0.0))) > 1e-6:
        raise ValueError('有界字界恢复的音符分析与人声时间偏移不一致。')
    if file_sha256(Path(source['path'])) != source['sha256']:
        raise ValueError('有界字界恢复的原人声摘要变化。')
    info = sf.info(local_path(source['path']))
    offset = source.get('offset_seconds', 0.0)
    next_id = max((detail['job_id'] for detail in reports), default=-1) + 1
    prior_usage = prior_recovery_usage(reports)
    progress_name = 'bounded_recovery_progress.json'
    path_report = 'bounded_group_paths.json'
    if word_anchor is None:
        planned, group_lines, budget = plan_recovery(chars, plan, reference, analysis, next_id, prior_usage)
    else:
        from lyrics_align_phrases import normalize
        from lyrics_word_anchor_recovery import word_anchor_jobs, retry_long_word_gaps
        if (word_anchor['source']['sha256'] != source['sha256'] or
                word_anchor['source'].get('offset_seconds', 0) != source.get('offset_seconds', 0)):
            raise ValueError('识别词与对齐使用的人声文件或起点不同。')
        planned = word_anchor_jobs(chars, word_anchor, normalize, reference, next_id, prior_usage)
        next_extra = max((j['job_id'] for j in planned), default=next_id - 1) + 1
        planned.extend(retry_long_word_gaps(chars, word_anchor, normalize, reference, output, planned, next_extra, prior_usage))
        group_lines = []
        progress_name = 'word_anchor_recovery_progress.json'
        path_report = 'word_anchor_group_paths.json'
        budget = dict(prior_usage, planned_windows=len(planned))
    if not planned:
        return result, reports, {'status': 'not_needed', 'groups': [], 'budget': budget,
                                 'unresolved_untimed_indices': [char['index'] for char in chars if char.get('start_seconds') is None]}
    progress = {'state': 'prepared', 'budget': budget, 'batches': [], 'completed_predictions': 0,
                'actual_total_crop_seconds': prior_usage['crop_seconds'], 'all_groups_verified': False}
    save_json(Path(output) / progress_name, progress)
    recovery = []
    adopted_ids = set()
    for ordinal, job in enumerate(planned):
        batch_index = ordinal // BATCH_SIZE
        if ordinal % BATCH_SIZE == 0:
            progress['batches'].append({'number': batch_index + 1, 'state': 'running',
                                       'planned_job_ids': [value['job_id'] for value in planned[ordinal:ordinal + BATCH_SIZE]],
                                       'completed_job_ids': []})
        progress['state'] = 'running'
        progress['current_job_id'] = job['job_id']
        save_json(Path(output) / progress_name, progress)
        started = time.perf_counter()
        new_id = job['job_id']
        first = max(0, math.floor((job['start_seconds'] - offset) * info.samplerate))
        last = min(info.frames, math.ceil((job['end_seconds'] - offset) * info.samplerate))
        last = min(last, first + math.floor(MAX_WINDOW_SECONDS * info.samplerate))
        actual_crop_seconds = (last - first) / info.samplerate
        if progress['actual_total_crop_seconds'] + actual_crop_seconds > MAX_TOTAL_CROP_SECONDS + 1e-7:
            raise ValueError('实际采样裁剪累计超过120秒恢复预算，未运行超额预测。')
        crop = Path(output) / 'crops' / f'bounded_boundary_{new_id:03d}.wav'
        crop.parent.mkdir(parents=True, exist_ok=True)
        audio, rate = sf.read(local_path(source['path']), start=first, stop=last, dtype='float32', always_2d=True)
        sf.write(crop, audio, rate, subtype='FLOAT')
        local = {**reference, 'text': job['reference_text'],
                 'lines': job.get('recovery_reference_lines',[reference['lines'][line] for line in job['line_indices']]),
                 'source': {'path': str(crop), 'sha256': file_sha256(crop), 'sample_rate': rate,
                            'channels': info.channels, 'duration_seconds': len(audio) / rate,
                            'offset_seconds': first / rate + offset}}
        detail = {'job_id': new_id, 'line_indices': job['line_indices'], 'crop': local['source'],
                  'original_source': source, 'anchor_evidence': job, 'reference_kind': reference['reference_kind'],
                  'timings': {'crop_decode_write_seconds': time.perf_counter() - started}}
        phrase_output = Path(output) / 'phrases' / f'bounded_boundary_{new_id:03d}'
        values = rejector(aligner(local, phrase_output, detail), local, detail)
        selected_indices=set(job.get('recovery_character_indices',[]))
        destinations = [character for character in result if character['index'] in selected_indices] if selected_indices else [character for character in result if character['line_index'] in job['line_indices']]
        if [character['text'] for character in destinations] != [value['text'] for value in values]:
            raise ValueError('有界重预测改变了原始歌词序列。')
        # Crops are quantized to real sample boundaries, so validate that actual crop.
        actual_job = {**job, 'start_seconds': local['source']['offset_seconds'],
                      'end_seconds': local['source']['offset_seconds'] + local['source']['duration_seconds']}
        save_json(phrase_output / 'characters_before_acoustic_support.json', values)
        accepted, support = filter_supported_prediction(values, analysis, actual_job)
        save_json(phrase_output / 'characters_after_acoustic_support.json', accepted)
        detail.update(status='real_tifa_prediction_completed', support=support,
                      total_characters=len(values), model_characters_with_time=sum(value['start_seconds'] is not None for value in values),
                      characters_with_time=sum(value['start_seconds'] is not None for value in accepted),
                      wall_seconds=time.perf_counter() - started, boundary_recovery=True)
        save_json(phrase_output / 'report.json', detail)
        reports.append(detail)
        save_json(Path(output) / 'phrase_reports.partial.json', {'source': source, 'phrases': reports})
        progress['completed_predictions'] += 1
        progress['actual_total_crop_seconds'] += actual_crop_seconds
        progress['batches'][batch_index]['completed_job_ids'].append(new_id)
        if (ordinal + 1) % BATCH_SIZE == 0 or ordinal + 1 == len(planned):
            progress['batches'][batch_index]['state'] = 'predictions_finished'
        progress['last_prediction_support_passed'] = support['passed']
        save_json(Path(output) / progress_name, progress)
        optional = job.get('recovery_adoption_mode') == 'optional_isolated_missing_character'
        if not support['supported_character_count'] and not optional:
            progress.update(state='failed', error='prediction_lacks_required_character_or_acoustic_support')
            save_json(Path(output) / progress_name, progress)
            raise ValueError('有界真实重预测没有任何有原声支持的歌词字，已保留全部原文和音素诊断，未填造时间。')
        trial, adoption = prepare_candidate_adoption(result, job, accepted, analysis)
        detail['candidate_adoption'] = adoption
        save_json(phrase_output / 'report.json', detail)
        if adoption['attempt_accepted']:
            result = trial
            adopted_ids.add(new_id)
        recovery.append({'original_job_ids': job['original_job_ids'], 'new_job_id': new_id,
                         'line_indices': job['line_indices'], 'characters_with_time': detail['characters_with_time'],
                         'window': job, 'support': support, 'candidate_adoption': adoption})
        gc.collect()
        torch.cuda.empty_cache()
    if conflicting_groups(result):
        progress.update(state='failed', error='cross_window_conflict_remains')
        save_json(Path(output) / progress_name, progress)
        raise ValueError('有界真实重预测后仍有跨窗冲突，不能人为顺排字界。')
    paths = []
    for group in group_lines:
        if not set(group['new_job_ids']).intersection(adopted_ids):
            continue
        group_characters = [character for character in result if character['line_index'] in group['line_indices']]
        paths.append({**group, **monotonic_group_support(group_characters, analysis)})
    save_json(Path(output) / path_report, {'passed': all(path['passed'] for path in paths), 'groups': paths})
    if not all(path['passed'] for path in paths):
        progress.update(state='failed', error='original_monotonic_group_path_failed')
        save_json(Path(output) / progress_name, progress)
        raise ValueError('有界真实重预测仍不能通过原有的整组单调字音匹配，未放宽阈值。')
    progress.update(state='complete', all_groups_verified=True)
    save_json(Path(output) / progress_name, progress)
    for detail in reports:
        if 'support' not in detail or detail['job_id'] not in {job['job_id'] for job in planned}:
            continue
        support = detail['support']
        accepted = detail['job_id'] in adopted_ids
        support.update(draft_accepted=accepted, partial_draft_accepted=accepted and not support['all_characters_supported'])
        detail['partial_draft_accepted'] = support['partial_draft_accepted']
        save_json(Path(output) / 'phrases' / f"bounded_boundary_{detail['job_id']:03d}" / 'report.json', detail)
    save_json(Path(output) / 'phrase_reports.partial.json', {'source': source, 'phrases': reports})
    return result, reports, {'status': 'real_tifa_bounded_joint_predictions_completed', 'groups': recovery,
                             'source_times_manually_shifted': False, 'max_window_seconds': MAX_WINDOW_SECONDS,
                             'maximum_predictions': MAX_WINDOWS, 'monotonic_group_paths': paths,
                             'budget': budget, 'actual_total_crop_seconds': progress['actual_total_crop_seconds'],
                             'adopted_prediction_ids': sorted(adopted_ids),
                             'rejected_optional_candidates': [item for item in recovery if not item['candidate_adoption']['attempt_accepted']],
                             'unresolved_untimed_indices': [char['index'] for char in result if char.get('start_seconds') is None]}
