"""Use a matching run of recognized Mandarin words to choose a local TIFA crop.

The recognizer chooses audio to retry. Only TIFA phonemes, voiced pitch and a
monotonic note assignment can supply the timestamps stored in the score.
"""
from difflib import SequenceMatcher
from math import floor, isfinite
from statistics import mean


def _unique_context(sequence, fragment):
    matches = (pos for pos in range(len(sequence) - len(fragment) + 1)
               if sequence[pos:pos + len(fragment)] == fragment)
    return next(matches, None) is not None and next(matches, None) is None


def word_anchor_jobs(chars, anchor, normalize, reference, starting_id, previous_usage, *, require_timed_context=False):
    from lyrics_bounded_recovery import (CONTEXT_SECONDS, MAX_WINDOWS, MAX_WINDOW_SECONDS,
        MAX_TOTAL_CROP_SECONDS, explicitly_unlocated_competition)
    units = [normalize(c['text']) for c in chars]
    observed = []
    offset = float(reference['source'].get('offset_seconds', 0))
    end_of_audio = offset + reference['source']['duration_seconds']
    def protected(char):
        return bool(char.get('human_review')) or explicitly_unlocated_competition(char)

    for segment in anchor['result']['segments']:
        for item in segment.get('words') or ():
            key = normalize(item.get('word') or '')
            try:
                a, b = float(item['start']) + offset, float(item['end']) + offset
                prob = float(item.get('probability', 0))
            except (KeyError, TypeError, ValueError):
                observed.append(('', 0, 0, 0))
                continue
            if not (key and all('\u3400' <= ch <= '\u9fff' for ch in key)
                    and isfinite(a+b+prob) and offset <= a < b <= end_of_audio):
                observed.append(('', 0, 0, 0))
                continue
            observed.extend((ch, a, b, prob) for ch in key)
    recognized = [w[0] for w in observed]
    matcher = SequenceMatcher(None, units, recognized, autojunk=False)
    jobs = []
    budget = MAX_TOTAL_CROP_SECONDS - previous_usage['crop_seconds']
    for first, origin, count in matcher.get_matching_blocks():
        if count < 4:
            continue
        indices = range(first, first+count)
        def word(j):
            return observed[origin + j - first]
        if require_timed_context:
            # Repeated choruses can have identical words. Insist that the
            # singer's existing nearby notes identify this occurrence in time.
            matching_times = {word(j)[1:3] for j in indices
                              if chars[j].get('start_seconds') is not None and word(j)[3] >= .7
                              and abs(chars[j]['start_seconds'] - word(j)[1]) < .5}
            if len(matching_times) < 3:
                continue
        for i in indices:
            if chars[i].get('start_seconds') is not None or protected(chars[i]):
                continue
            if any(chars[i]['index'] in job['recovery_character_indices'] for job in jobs):
                continue
            left = right = i
            # Include adjacent words until the old assignment again agrees with
            # the transcript. This also repairs the neighbor that stole the slot.
            for direction in (-1, 1):
                j = i
                while j+direction in indices:
                    other=j+direction
                    early, late=sorted((j,other))
                    if word(late)[1]-word(early)[2]>1.25 or protected(chars[other]):
                        break
                    w=word(other)
                    if word(max(right,other))[2]-word(min(left,other))[1]+2*CONTEXT_SECONDS>MAX_WINDOW_SECONDS: break
                    left=min(left,other); right=max(right,other); j=other
                    c=chars[other]
                    neighbor = other + direction
                    if direction == 1:
                        boundary = chars[neighbor].get('start_seconds') if neighbor < len(chars) else end_of_audio
                        has_room = boundary is not None and boundary >= w[2] - .04
                    else:
                        boundary = chars[neighbor].get('end_seconds') if neighbor >= 0 else offset
                        has_room = boundary is not None and boundary <= w[1] + .04
                    if (has_room and c.get('start_seconds') is not None and c.get('end_seconds') is not None
                            and abs(c['start_seconds']-w[1])<.22 and abs(c['end_seconds']-w[2])<.22):
                        break
            # Repeated refrains need enough textual context to distinguish the
            # occurrence. All reused time bounds refer to the same source audio.
            lo,hi=i,i+1
            while hi-lo<12 and (lo>first or hi<first+count):
                lo=max(first,lo-1);hi=min(first+count,hi+1)
            phrase=units[lo:hi]
            if not _unique_context(units, phrase) or not _unique_context(recognized, phrase):
                continue
            if right-left<2 or mean(word(j)[3] for j in range(left,right+1))<.70: continue
            # Don't clip a recognized multi-character word at the crop edges.
            if left>first and word(left)[1:3]==word(left-1)[1:3]: continue
            if right+1<first+count and word(right)[1:3]==word(right+1)[1:3]: continue
            a=max(offset,word(left)[1]-CONTEXT_SECONDS);b=min(end_of_audio,word(right)[2]+CONTEXT_SECONDS)
            if b-a>min(MAX_WINDOW_SECONDS,budget) or len(jobs)+previous_usage['windows']>=MAX_WINDOWS: continue
            values=chars[left:right+1];ids=[c['index'] for c in values]
            if any(set(ids).intersection(job['recovery_character_indices']) for job in jobs):continue
            text=''.join(c['text'] for c in values)
            jobs.append({'job_id':starting_id+len(jobs),'line_indices':sorted({c['line_index'] for c in values}),
                         'original_job_ids':sorted({c['phrase_job_id'] for c in values if c.get('phrase_job_id') is not None}),
                         'reference_text':text,'recovery_reference_lines':[text], 'recovery_character_indices':ids,
                         'start_seconds':a,'end_seconds':b, 'warnings':['local_word_boundaries_require_listening'],
                         'window_method':'recognized_text_context_with_new_phoneme_prediction',
                         'recovery_adoption_mode':'optional_isolated_missing_character'})
            budget-=b-a
    # A displaced neighbor is sometimes itself a retry candidate. Adopt the
    # two adjacent text ranges together so neither has to overlap stale times.
    combined = []
    for job in jobs:
        old = combined[-1] if combined else None
        gap = job['start_seconds'] - old['end_seconds'] if old else 0
        if (old and old['recovery_character_indices'][-1]+1 == job['recovery_character_indices'][0]
                and 0 <= gap <= 1.5 and gap <= budget
                and job['end_seconds']-old['start_seconds'] <= MAX_WINDOW_SECONDS):
            old['end_seconds'] = job['end_seconds']
            old['recovery_character_indices'].extend(job['recovery_character_indices'])
            old['line_indices'] = sorted(set(old['line_indices']+job['line_indices']))
            old['original_job_ids'] = sorted(set(old['original_job_ids']+job['original_job_ids']))
            old['recovery_reference_lines'] += job['recovery_reference_lines']
            old['reference_text'] = '\n'.join(old['recovery_reference_lines'])
            budget -= gap
        else:
            combined.append(job)
    positions = {char['index']: pos for pos, char in enumerate(chars)}
    for job in combined:
        left = positions[job['recovery_character_indices'][0]]
        right = positions[job['recovery_character_indices'][-1]]
        # Context is helpful only in free audio. A cropped model otherwise
        # tries to put the edge syllable on the neighboring singer's syllable.
        before = chars[left - 1].get('end_seconds') if left else None
        after = chars[right + 1].get('start_seconds') if right + 1 < len(chars) else None
        if before is not None and 0 < before - job['start_seconds'] <= CONTEXT_SECONDS + .04:
            job['start_seconds'] = before
        if after is not None and 0 < job['end_seconds'] - after <= CONTEXT_SECONDS + .04:
            job['end_seconds'] = after
    return combined


def retry_long_word_gaps(chars, anchor, normalize, reference, output, planned, starting_id, previous_usage):
    """Listen again near a reliably placed neighbor after a long unsolved gap."""
    from pathlib import Path
    import soundfile as sf
    from lyrics_bounded_recovery import MAX_WINDOWS, MAX_TOTAL_CROP_SECONDS, explicitly_unlocated_competition
    from lyrics_transcribe import file_sha256, transcribe
    from lyrics_window_recovery import globalize_segment
    from workspace_location import local_path

    source = reference['source']
    offset = source.get('offset_seconds', 0.)
    extra = []
    handled = {idx for job in planned for idx in job['recovery_character_indices']}
    usage = {'windows': previous_usage['windows'] + len(planned),
             'crop_seconds': previous_usage['crop_seconds'] + sum(j['end_seconds'] - j['start_seconds'] for j in planned)}
    attempts = []
    for pos, char in enumerate(chars):
        if char.get('start_seconds') is not None or char['index'] in handled or char.get('human_review') or explicitly_unlocated_competition(char):
            continue
        before = next((c for c in reversed(chars[:pos]) if c.get('end_seconds') is not None), None)
        after = next((c for c in chars[pos+1:] if c.get('start_seconds') is not None), None)
        if not before or not after or after['start_seconds'] - before['end_seconds'] < 4:
            continue
        if after['line_index'] != char['line_index'] or not all('\u3400' <= ch <= '\u9fff' for ch in char['text']):
            continue
        # Use whole seconds relative to the source so retries do not depend on
        # sub-frame rounding of a neighbor in a previous alignment.
        center = offset + floor(after['start_seconds'] - offset)
        start = max(offset, center - 10)
        end = min(offset + source['duration_seconds'], center + 8)
        if any(abs(start - a) < 1 for a in attempts):
            continue
        if len(attempts) >= 2 or usage['windows'] >= MAX_WINDOWS or usage['crop_seconds'] >= MAX_TOTAL_CROP_SECONDS:
            break
        folder = Path(output) / 'word_gap_asr' / str(char['index'])
        folder.mkdir(parents=True, exist_ok=True)
        with sf.SoundFile(local_path(source['path'])) as audio:
            rate = audio.samplerate
            first = round((start - offset) * rate)
            audio.seek(first)
            samples = audio.read(round((end - start) * rate), always_2d=True, dtype='float32')
        path = folder / 'vocals.wav'
        sf.write(path, samples, rate, subtype='FLOAT')
        crop = {'path': str(path.resolve()), 'sha256': file_sha256(path), 'sample_rate': rate, 'channels': samples.shape[1],
                'duration_seconds': len(samples)/rate, 'offset_seconds': offset + first/rate}
        from lyrics_transcribe import ROOT
        # The desktop pipeline already keeps a fast second recognizer for short phrases.
        model = 'turbo' if (ROOT / '.cache/whisper/large-v3-turbo.pt').is_file() else anchor['configuration']['model']
        raw, _ = transcribe(crop, model, folder, False, language='zh')
        if raw['source']['sha256'] != crop['sha256']:
            raise ValueError('短句识别结果与裁取的人声文件不符。')
        attempts.append(start)
        segments = [globalize_segment(s, crop['offset_seconds'], offset) for s in raw['result']['segments']]
        line = [c for c in chars if c['line_index'] == char['line_index']]
        jobs = word_anchor_jobs(line, {'result': {'segments': segments}}, normalize, reference, starting_id + len(extra), usage,
                                require_timed_context=True)
        for job in jobs:
            indices = set(job['recovery_character_indices'])
            if char['index'] not in indices or handled.intersection(indices):
                continue
            job['job_id'] = starting_id + len(extra)
            job['local_asr_crop'] = crop
            extra.append(job)
            handled.update(indices)
            usage['windows'] += 1
            usage['crop_seconds'] += job['end_seconds'] - job['start_seconds']
    return extra

