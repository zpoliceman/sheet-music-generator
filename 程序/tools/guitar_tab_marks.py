"""Choose a TAB glyph from the printed grip and the actual string and fret."""
from bisect import bisect_right
from operator import itemgetter


def grip_tab_mark(grip, string, fret, cross='×', *, note_id=None, endpoint_ids=()):
    if note_id in endpoint_ids:
        return str(fret)
    if grip is not None:
        if (int(string), fret) in grip.get('_explicit_frets', ()):
            return str(fret)
        frets = grip['frets']
        held = frets.get(int(string), frets.get(str(string), -1))
        if held >= 0 and held == fret:
            return cross
    return str(fret)


def guide_span_at(spans, tick):
    """Find the half-open interval in a sorted, non-overlapping guide."""
    i = bisect_right(spans, tick, key=itemgetter('start')) - 1
    if i >= 0 and tick < spans[i]['end']:
        span = spans[i]
        grip = span.get('grip')
        if grip and (marks := grip.get('_technique_marks', {}).get(tick)):
            return dict(span, grip=dict(grip, _explicit_frets=marks))
        return span


def performance_print_view(form, bars, guitar):
    """给演奏表的临时指型附上端点拍位。印图和回读都经 guide_span_at 查询。"""
    if not (guitar.get('default_pattern_actions') or guitar.get('instrumental_techniques')):
        return form
    from guitar_performance_actions import display_layers, performance_layers, technique_endpoint_note_ids, relative_rows
    actions, techniques = performance_layers(guitar)
    ids = technique_endpoint_note_ids(guitar)
    endpoints = [n for n in guitar['notes'] if n['id'] in ids]
    measures, sources = [], {}
    for bar, row in zip(bars, form['measures'], strict=True):
        start, end = bar['start_tick'], bar['end_tick']
        gestures, relations = display_layers(actions, techniques, start, end)
        current = dict(row)
        if gestures:
            current['actions'] = gestures
        if relations:
            current['techniques'] = relations
            # Keep visit-specific identifiers out of the foldable measure.
            sources[len(measures)] = relative_rows(techniques, start, end)
        marks = {}
        for note in endpoints:
            if start <= note['start_tick'] < end:
                marks.setdefault(note['start_tick']-start, []).append((note['string'], note['fret']))
        if marks:
            current['grips'] = [dict(e, grip=dict(e['grip'], _technique_marks=marks)) for e in row['grips']]
        measures.append(current)
    return dict(form, measures=measures, _technique_sources=sources)
