"""Recover supported outside text without inventing timing for competing text.

Written parentheses define a bounded text hypothesis, not a backing-vocal label.
Only a complete existing ASR text match and a rejected outside character can
trigger a real TIFA prediction. Unsupported competing text remains in the full
reference, with its original candidates/phonemes retained and public time unset.
"""
from __future__ import annotations
import copy
import gc
import math
from pathlib import Path
import time

VERSION = 1
MAX_JOBS = 4
MAX_WINDOW_SECONDS = 24.0
MAX_EXTRA_PREDICTIONS = 12
MAX_EXTRA_AUDIO_SECONDS = 120.0


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _fragments(text):
    pairs = {'(': ')', '（': '）'}
    stack, buffer, fragments = [], [], []
    for letter in text:
        if letter in pairs:
            if not stack and buffer:
                fragments.append(('outside', ''.join(buffer)))
                buffer = []
            stack.append(pairs[letter])
            buffer.append(letter)
        elif letter in pairs.values():
            _require(stack and stack[-1] == letter, '括号歌词的括号不匹配，不能恢复。')
            buffer.append(letter)
            stack.pop()
            if not stack:
                fragments.append(('inside', ''.join(buffer)))
                buffer = []
        else:
            buffer.append(letter)
    _require(not stack, '括号歌词没有闭合，不能恢复。')
    if buffer:
        fragments.append(('outside', ''.join(buffer)))
    return fragments


def _identity(chars):
    return [(char['index'], char['text'], char['line_index'], char.get('unit_kind')) for char in chars]


def _split_job(chars, reference, job):
    from lyrics_tokens import text_units
    selected = [char for char in chars if char['line_index'] in job['line_indices']]
    expected = '\n'.join(reference['lines'][line] for line in job['line_indices'])
    _require(expected == job['reference_text'], '括号恢复句窗与原始歌词文本不一致。')
    cursor, outside, inside, text = 0, [], [], []
    for line in job['line_indices']:
        outside_line = []
        for kind, literal in _fragments(reference['lines'][line]):
            units = text_units(literal)
            destinations = selected[cursor:cursor + len(units)]
            _require([unit['text'] for unit in units] == [char['text'] for char in destinations],
                     '括号歌词不能按原文索引完整重建。')
            cursor += len(units)
            if kind == 'outside':
                outside.extend(char['index'] for char in destinations)
                outside_line.append(literal)
            else:
                inside.extend(char['index'] for char in destinations)
        text.append(''.join(outside_line))
    _require(cursor == len(selected), '括号恢复没有完整保留原句字符。')
    outside_text = '\n'.join(text)
    by_index = {char['index']: char for char in selected}
    _require([unit['text'] for unit in text_units(outside_text)] == [by_index[index]['text'] for index in outside],
             '删除括号上下文会合并歌词单位，不能自动恢复。')
    return {'outside_text': outside_text, 'outside_indices': outside, 'inside_indices': inside}


def _has_rejected_outside(char):
    return ((char.get('start_seconds') is None or char.get('end_seconds') is None)
            and char.get('method') == 'tifa_alignment_rejected'
            and ('candidate_start_seconds' in char or char.get('phoneme_source')))


def recovery_candidates(chars, plan, reference):
    from lyrics_align_phrases import normalize
    by_index = {char['index']: char for char in chars}
    candidates = []
    for job in plan.get('jobs', []):
        if job.get('status') != 'candidate_window' or not any(mark in job.get('reference_text', '') for mark in ('(', '（')):
            continue
        try:
            split = _split_job(chars, reference, job)
        except ValueError:
            # Unbalanced annotations or token changes do not authorize a rewrite.
            continue
        if not split['inside_indices'] or not split['outside_indices']:
            continue
        if not any(_has_rejected_outside(by_index[index]) for index in split['outside_indices']):
            continue
        matches = job.get('matches', [])
        if not matches or any(match.get('kind') != 'match' or not match.get('asr_text') for match in matches):
            continue
        segments = [segment for match in matches for segment in match.get('segments', [])]
        if not segments or len(segments) != len(set(segments)) or segments != sorted(segments):
            continue
        observed = ''.join(match['asr_text'] for match in matches)
        if normalize(observed) != normalize(split['outside_text']):
            continue
        candidates.append({'original_job': copy.deepcopy(job), **split,
                           'complete_existing_asr_text': observed,
                           'trigger_rejected_indices': [index for index in split['outside_indices']
                                                        if _has_rejected_outside(by_index[index])]})
    if len(candidates) > MAX_JOBS:
        raise ValueError('括号上下文恢复超过四次真实预测预算，保留原预测待复核。')
    all_indices = [index for candidate in candidates for index in
                   candidate['outside_indices'] + candidate['inside_indices']]
    _require(len(all_indices) == len(set(all_indices)), '括号恢复候选重复覆盖同一原文，不能重复改写。')
    for candidate in candidates:
        job = candidate['original_job']
        _require(0 < job['end_seconds'] - job['start_seconds'] <= MAX_WINDOW_SECONDS,
                 '括号正文恢复的原句窗超过24秒，不能自动扩大预测范围。')
    return candidates


def recover_embedded_lyrics(chars, plan, reference, analysis, output, phrase_reports, aligner, rejector):
    from lyrics_align import reference_characters
    from lyrics_bounded_recovery import validate_prediction, monotonic_group_support
    from lyrics_transcribe import file_sha256, save_json
    from workspace_location import local_path
    _require(_identity(chars) == _identity(reference_characters(reference)),
             '括号恢复输入与全曲权威原文索引不一致。')
    candidates = recovery_candidates(chars, plan, reference)
    if not candidates:
        return chars, phrase_reports, {'status': 'not_needed', 'version': VERSION, 'jobs': []}
    source = reference['source']
    _require(analysis.get('source', {}).get('sha256') == source['sha256']
             and plan.get('source', {}).get('sha256') == source['sha256'],
             '括号恢复的原文、句窗与旋律音轨来源不同。')
    offset = float(source.get('offset_seconds', 0))
    _require(abs(float(analysis['source'].get('offset_seconds', 0)) - offset) <= 1e-6
             and abs(float(plan['source'].get('offset_seconds', 0)) - offset) <= 1e-6,
             '括号恢复的原文、句窗与旋律时间偏移不同。')
    path = local_path(source['path'])
    _require(file_sha256(path) == source['sha256'], '括号恢复原人声音轨摘要已经改变。')
    import soundfile as sf
    info = sf.info(path)
    previous_extra = [report for report in phrase_reports
                      if report.get('recovery_kind') or report.get('boundary_recovery')]
    extra_seconds = sum(float(report.get('crop', {}).get('duration_seconds', 0)) for report in previous_extra)
    proposed_seconds = sum(
        (min(info.frames, math.ceil((candidate['original_job']['end_seconds'] - offset) * info.samplerate))
         - max(0, math.floor((candidate['original_job']['start_seconds'] - offset) * info.samplerate))) / info.samplerate
        for candidate in candidates)
    _require(len(previous_extra) + len(candidates) <= MAX_EXTRA_PREDICTIONS
             and extra_seconds + proposed_seconds <= MAX_EXTRA_AUDIO_SECONDS,
             '歌词额外恢复预测超过共同十二窗或120秒预算，保留原预测待复核。')
    result, reports = copy.deepcopy(chars), copy.deepcopy(phrase_reports)
    before = _identity(chars)
    folder = Path(output) / 'embedded_recovery'
    folder.mkdir(parents=True, exist_ok=False)
    original_snapshot = folder / 'original_characters.json'
    save_json(original_snapshot, {'source': source, 'characters': chars,
                                  'reference_text': reference['text'], 'lines': reference['lines']})
    original_sha = file_sha256(original_snapshot)
    next_id = max((report['job_id'] for report in reports), default=-1) + 1
    recovered = []
    for number, candidate in enumerate(candidates):
        started = time.perf_counter()
        original_job, new_id = candidate['original_job'], next_id + number
        _require(offset <= original_job['start_seconds'] < original_job['end_seconds'] <= offset + source['duration_seconds'],
                 '括号恢复的原句窗超出当前原音轨。')
        first = max(0, math.floor((original_job['start_seconds'] - offset) * info.samplerate))
        last = min(info.frames, math.ceil((original_job['end_seconds'] - offset) * info.samplerate))
        crop = folder / ('crop_' + str(new_id).zfill(3) + '.wav')
        audio, rate = sf.read(path, start=first, stop=last, dtype='float32', always_2d=True)
        sf.write(crop, audio, rate, subtype='FLOAT')
        crop_source = {'path': str(crop), 'sha256': file_sha256(crop), 'sample_rate': rate,
                       'channels': info.channels, 'duration_seconds': len(audio) / rate,
                       'offset_seconds': first / rate + offset}
        local = {**reference, 'text': candidate['outside_text'], 'lines': [candidate['outside_text']], 'source': crop_source}
        prediction = folder / ('prediction_' + str(new_id).zfill(3))
        detail = {'job_id': new_id, 'line_indices': list(original_job['line_indices']),
                  'crop': crop_source, 'original_source': source, 'reference_kind': reference['reference_kind'],
                  'timings': {}, 'embedded_context_recovery': True,
                  'recovery_kind': 'embedded_lyric_competition',
                  'original_job_id': original_job['job_id'], 'anchor_evidence': candidate,
                  'original_characters_snapshot': str(original_snapshot), 'original_snapshot_sha256': original_sha}
        values = aligner(local, prediction, detail)
        save_json(prediction / 'characters_before_rejection.json', {'characters': values})
        values = rejector(copy.deepcopy(values), local, detail)
        by_index = {char['index']: char for char in result}
        _require([value['text'] for value in values] == [by_index[index]['text'] for index in candidate['outside_indices']],
                 '括号正文真实预测改变了原文单位或顺序。')
        for value, index in zip(values, candidate['outside_indices']):
            value['index'] = index
            value['line_index'] = by_index[index]['line_index']
        actual_job = {'start_seconds': crop_source['offset_seconds'],
                      'end_seconds': crop_source['offset_seconds'] + crop_source['duration_seconds']}
        support = validate_prediction(values, analysis, actual_job)
        detail.update(status='real_tifa_prediction_completed', support=support,
                      total_characters=len(values), characters_with_time=sum(value['start_seconds'] is not None for value in values))
        save_json(prediction / 'characters_after_rejection.json', {'characters': values})
        save_json(prediction / 'report.json', detail)
        _require(support['passed'], '括号外正文仍有拒绝字或缺少原音符核音支持，已保留新旧预测，不能替换。')
        _require(all(right['start_seconds'] >= left['end_seconds'] - 1e-6 for left, right in zip(values, values[1:])),
                 '括号外正文真实预测仍有逆序或重叠，不能替换。')
        # Include the immediate surrounding located characters as unchanged
        # context. Their boundaries must remain feasible with the recovered group.
        first_index, last_index = min(candidate['outside_indices'] + candidate['inside_indices']), max(candidate['outside_indices'] + candidate['inside_indices'])
        previous = [char for char in result if char['index'] < first_index and char.get('start_seconds') is not None]
        following = [char for char in result if char['index'] > last_index and char.get('start_seconds') is not None]
        context = ([copy.deepcopy(previous[-1])] if previous else []) + copy.deepcopy(values) + ([copy.deepcopy(following[0])] if following else [])
        _require(all(right['start_seconds'] >= left['end_seconds'] - 1e-6 for left, right in zip(context, context[1:])),
                 '恢复正文与原相邻歌词时间冲突，不能替换。')
        path_support = monotonic_group_support(context, analysis)
        detail['monotonic_group_support'] = path_support
        detail['wall_seconds'] = time.perf_counter() - started
        save_json(prediction / 'report.json', detail)
        _require(path_support['passed'], '括号正文与相邻歌词没有通过原有整组单调字音路径，不能替换。')
        for value in values:
            destination = by_index[value['index']]
            old = copy.deepcopy(destination)
            destination.update(value)
            destination.update(index=old['index'], line_index=old['line_index'],
                               phrase_job_id=new_id, group_id=f'embedded_{new_id}_{value.get("group_id")}',
                               method='tifa_embedded_context_recovery', alignment_scope='embedded_outside_text_recovery',
                               recovery_original_job_ids=[original_job['job_id']],
                               embedded_lyric_original=old,
                               warnings=list(dict.fromkeys(value.get('warnings', []) + ['embedded_context_recovery_requires_review'])))
            # Rejected old boundaries remain in the immutable original record,
            # never as an active competing candidate on the accepted replacement.
            destination.pop('candidate_start_seconds', None)
            destination.pop('candidate_end_seconds', None)
        for index in candidate['inside_indices']:
            destination = by_index[index]
            old = copy.deepcopy(destination)
            if old.get('start_seconds') is not None:
                destination.setdefault('candidate_start_seconds', old['start_seconds'])
                destination.setdefault('candidate_end_seconds', old['end_seconds'])
            destination.update(start_seconds=None, end_seconds=None,
                               method='embedded_lyric_competition_unlocated', embedded_lyric_original=old,
                               recovery_scope='embedded_lyric_competition',
                               unlocated_reason='embedded_lyric_competition',
                               embedded_lyric_competition={'version': VERSION, 'recovery_job_id': new_id,
                                   'outside_indices': list(candidate['outside_indices']),
                                   'position': 'unlocated', 'voice_classification': 'unresolved',
                                   'normal_publication_allowed': False},
                               warnings=list(dict.fromkeys(old.get('warnings', []) +
                                   ['embedded_text_competes_with_recovered_text', 'position_unresolved_requires_review', 'alignment_unassigned'])))
            destination['warnings'] = list(dict.fromkeys(destination['warnings'] + ['embedded_lyric_competition_unlocated']))
        _require(file_sha256(path) == source['sha256'], '括号恢复过程中原人声音轨摘要变化。')
        reports.append(detail)
        item = {'original_job_id': original_job['job_id'], 'new_job_id': new_id,
                'recovered_outside_indices': list(candidate['outside_indices']),
                'unlocated_competing_indices': list(candidate['inside_indices']),
                'originally_rejected_outside_indices': list(candidate['trigger_rejected_indices']),
                'support': support, 'monotonic_group_support': path_support,
                'new_raw_alignment': detail.get('raw_alignment'), 'crop': crop_source,
                'original_snapshot': str(original_snapshot), 'original_snapshot_sha256': original_sha,
                'voice_classification': 'unresolved', 'normal_publication_allowed': False}
        recovered.append(item)
        save_json(folder / 'recovery.partial.json', {'jobs': recovered})
        save_json(Path(output) / 'phrase_reports.partial.json', {'source': source, 'phrases': reports})
        gc.collect()
    _require(_identity(result) == before, '括号恢复改变了全曲原文、索引或行号。')
    evidence = {'status': 'supported_outside_text_recovered_competing_text_unlocated', 'version': VERSION,
                'jobs': recovered, 'character_count_preserved': len(result),
                'source_times_manually_shifted': False, 'asr_times_used_as_character_boundaries': False,
                'original_text_and_phonemes_retained': True, 'voice_classification': 'unresolved',
                'normal_publication_allowed': False, 'requires_manual_review': True,
                'maximum_predictions': MAX_JOBS, 'maximum_window_seconds': MAX_WINDOW_SECONDS}
    evidence.update(shared_maximum_predictions=MAX_EXTRA_PREDICTIONS,
                    shared_maximum_audio_seconds=MAX_EXTRA_AUDIO_SECONDS,
                    previously_consumed_extra_seconds=extra_seconds,
                    newly_consumed_extra_seconds=proposed_seconds)
    save_json(folder / 'recovery.json', evidence)
    return result, reports, evidence
