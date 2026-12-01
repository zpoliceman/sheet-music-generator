"""依据录音中连续的低音决定哪些和弦需要指定低音。"""
from collections import Counter
from itertools import groupby


def clear_bass(window, *, minimum=.55, margin=.20):
    if window.get('below_harmonic_analysis_energy_floor'):
        return None
    values = window['bass_chroma']
    first, second = sorted(range(12), key=values.__getitem__, reverse=True)[:2]
    if values[first] >= minimum and values[first] - values[second] >= margin:
        return first
    return None


def mark_bass_lines(windows, choices):
    """逐拍标记实际连贯的级进或持续低音。无音高依据的拍子会打断连接。"""
    if len(windows) != len(choices):
        raise ValueError('低音观察和和弦的拍数不一致')
    strong = [clear_bass(window) for window in windows]
    pitches = strong.copy()
    # 同一音连续两拍领先，即使有一拍较轻，也能说明相邻低音的走向。
    # 这类较轻的音只能给前后文作证。转位自身仍需至少一拍清楚可辨。
    moderate = [clear_bass(w, minimum=.45, margin=.18) for w in windows]
    for pitch, indices in groupby(range(len(windows)), key=moderate.__getitem__):
        group = list(indices)
        if pitch is not None and len(group) >= 2:
            for i in group:
                pitches[i] = pitch
    for pitch, indices in groupby(range(len(windows)), key=pitches.__getitem__):
        indices = list(indices)
        start, end = indices[0], indices[-1] + 1
        reason = None
        if pitch is not None and any(strong[i] == pitch for i in indices):
            roots = {choices[i]['root_pc'] for i in indices}
            if len(roots) > 1 and pitch in roots:
                reason = 'held_across_chord_change'
            elif start and end < len(windows):
                before, after = pitches[start-1], pitches[end]
                if before is not None and after is not None:
                    steps = ((pitch-before) % 12, (after-pitch) % 12)
                    stepwise = all(s in (1, 2) for s in steps) or all(s in (10, 11) for s in steps)
                    separate_chord = (len(indices) >= 2 or
                                      choices[start]['root_pc'] not in (choices[start-1]['root_pc'], choices[end]['root_pc']))
                    if stepwise and separate_chord:
                        reason = 'stepwise_bass_line'
        for i in indices:
            windows[i]['bass_line_pc'] = pitch if reason else None
            windows[i]['bass_line_reason'] = reason


def span_bass(windows, start, end, root, chord_tones):
    """只有明确的低音走向覆盖这段和弦至少三分之二时才指定转位。"""
    support = Counter()
    for window in windows:
        pitch = window.get('bass_line_pc')
        if pitch is not None and pitch in chord_tones:
            duration = min(end, window['end_tick']) - max(start, window['start_tick'])
            if duration > 0:
                support[pitch] += duration
    if support and end > start:
        pitch, ticks = support.most_common(1)[0]
        if 3 * ticks >= 2 * (end-start):
            return pitch
    return root
