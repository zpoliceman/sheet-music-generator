"""Fit printed figures to a fixed musical grid without moving an onset."""
from collections import defaultdict
from dataclasses import dataclass

# These dimensions are in unscaled SVG units. The regular profile includes
# 1.8 units of side bearing around text. Retain part of it in the tight profile.
SIDE_BEARING_TRIM = 1.1
FIGURE_GAP = 3.5
MIN_FIGURE_WIDTH = .80


@dataclass
class Ink:
    time: float
    left: float
    right: float
    column: float
    band: str
    width: float = 1.
    minimum_width: float = MIN_FIGURE_WIDTH

    @property
    def numeral(self):
        return self.band.endswith('_note')


def leave_space(a, b, available):
    """Narrow just the figures facing a tight gap; fret marks stay full size."""
    need = a.right * a.width - b.left * b.width
    if need <= available:
        return
    fixed = (0. if a.numeral else a.right) - (0. if b.numeral else b.left)
    adjustable = need - fixed
    if adjustable <= 0:
        return
    ratio = max(0., (available - fixed) / adjustable)
    for mark in (a,b):
        if mark.numeral:
            mark.width = max(mark.minimum_width, mark.width * ratio)


def compact_figures(units, pixels_per_tick, boundary_padding):
    """Return measured row copies. Keep the originals for other possible breaks."""
    per_staff = defaultdict(list)
    bar_ink = []
    start = 0.
    for unit in units:
        marks = []
        for band, entries in unit['bands'].items():
            if not (band.endswith('_note') or 'string' in band):
                continue
            for x, (lo, hi) in entries.items():
                if band.endswith('_note'):
                    lo, hi = min(0., lo + SIDE_BEARING_TRIM), max(0., hi - SIDE_BEARING_TRIM)
                mark = Ink(start + unit['clock_points'][x], lo, hi, x, band,
                           minimum_width=unit.get('minimum_figure_width',.39))
                marks.append(mark)
                if mark.numeral:
                    per_staff[band].append(mark)
        bar_ink.append(marks)
        start += unit['time_duration']
    for marks in per_staff.values():
        marks.sort(key=lambda m: m.time)
        for left, right in zip(marks, marks[1:]):
            if right.time > left.time:
                leave_space(left, right, (right.time - left.time) * pixels_per_tick - FIGURE_GAP)
    for i, (left_marks, right_marks) in enumerate(zip(bar_ink, bar_ink[1:])):
        gap = sum(boundary_padding({**units[i], 'figure_widths': {}}, {**units[i+1], 'figure_widths': {}}))
        for left in left_marks:
            for right in right_marks:
                leave_space(left, right, (right.time - left.time) * pixels_per_tick - gap)

    result = []
    for unit, marks in zip(units, bar_ink):
        bands = {b:items for b,items in unit['bands'].items() if not b.endswith('_note')}
        widths = defaultdict(dict)
        bounds = {}
        for mark in marks:
            lo, hi = mark.left * mark.width, mark.right * mark.width
            if mark.numeral:
                bands.setdefault(mark.band+'_tight', {})[mark.column] = (lo, hi)
                if mark.width < 1.:
                    widths[mark.band][mark.column] = mark.width
            t = unit['clock_points'][mark.column]
            old_lo, old_hi = bounds.get(t, (lo, hi))
            bounds[t] = min(old_lo, lo), max(old_hi, hi)
        result.append({**unit, 'bands': bands, 'figure_widths': dict(widths),
                       'barline_ink': [(t,*extents) for t, extents in bounds.items()]})
    return result


def fit_words(units, scale):
    """Keep the note over its word. Use spare space beside nearby lyrics first."""
    voices = defaultdict(list)
    offset = 0.
    revised = [{**u, 'bands': dict(u['bands']), 'word_layout': {}} for u in units]
    for index, unit in enumerate(units):
        for band, marks in unit['bands'].items():
            if band.endswith('_lyric'):
                for x, (lo, hi) in marks.items():
                    voices[band].append(((offset+unit['clock_points'][x])*scale, index, x, lo, hi))
        offset += unit['time_duration']
    for band, words in voices.items():
        words.sort()
        # A word cannot reach across this gap even at its maximum permitted shift.
        groups = []
        for word in words:
            pos, _, _, lo, hi = word
            if not groups or pos + lo - min(-lo,hi) > group_end + 3:
                groups.append([])
                group_end = -float('inf')
            groups[-1].append(word)
            group_end = max(group_end, pos + hi + min(-lo,hi))
        for group in groups:
            if all(a[0]+a[4]+3 <= b[0]+b[3] for a,b in zip(group,group[1:])):
                continue
            for width in (1., .86, .74, .64):
                shifts = word_shifts(group, width)
                if shifts is not None:
                    break
            else:
                return None
            for (_, index, x, lo, hi), shift in zip(group, shifts):
                if width == 1 and abs(shift) < 1e-8:
                    continue
                u = revised[index]
                if band not in u['word_layout']:
                    u['word_layout'][band] = {}
                    u['bands'][band] = dict(u['bands'][band])
                u['bands'][band][x] = lo*width+shift, hi*width+shift
                u['word_layout'][band][x] = width, shift
    return revised


def word_shifts(words, width):
    # Reserve room for later words right-to-left, then keep each word as
    # close to its note as possible. The note stays inside the printed word.
    shifts = [max(0., min(-lo,hi)*width-4.) for _,_,_,lo,hi in words]
    latest = [word[0]+shift for word,shift in zip(words,shifts)]
    for i in range(len(words)-2, -1, -1):
        gap = (words[i][4]-words[i+1][3])*width + 3.
        latest[i] = min(latest[i], latest[i+1]-gap)
    previous_end = -float('inf')
    result = []
    for (pos, _, _, lo, hi), shift, right in zip(words, shifts, latest):
        left = max(pos-shift, previous_end+3.-lo*width)
        if left > right+1e-7:
            return None
        centre = max(left, min(pos, right))
        result.append(centre-pos)
        previous_end = centre+hi*width
    return result
