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
    from guitar_rhythm_beams import verified_attack_durations
    from guitar_technique_notation import performance_placements

    actions, techniques = performance_layers(guitar)
    ids = technique_endpoint_note_ids(guitar)
    endpoints = [n for n in guitar['notes'] if n['id'] in ids]
    durations = verified_attack_durations(guitar) if techniques else {}
    sounding = {}
    for note in guitar['notes']:
        if note['start_tick'] in durations:
            sounding.setdefault(note['start_tick'], []).append((int(note['string']), note['fret']))
    measures, sources = [], {}
    for bar, row in zip(bars, form['measures'], strict=True):
        start, end = bar['start_tick'], bar['end_tick']
        gestures, relations = display_layers(actions, techniques, start, end)
        current = dict(row)
        if gestures:
            current['actions'] = gestures
        if relations:
            key = itemgetter('at', 'target_at', 'string')
            relations.sort(key=key)
            measure_sources = sorted(relative_rows(techniques, start, end), key=key)
            notes = row.get('notes', ())
            if notes:
                printed = {}
                for note in notes:
                    printed.setdefault(note['at'], []).append((int(note['string']), note['fret']))
                explicit = {at: durations[start+at] for at, frets in printed.items()
                            if start+at in durations and sorted(frets) == sorted(sounding[start+at])}
                layout = performance_placements(measure_sources, notes, current.get('actions', ()), bar, explicit)
                for source, (options, ink) in zip(measure_sources, layout, strict=True):
                    source['_technique_layout'] = options
                    source['_technique_ink'] = ink
            current['techniques'] = relations
            # Keep visit-specific identifiers out of the foldable measure.
            sources[len(measures)] = measure_sources
        marks = {}
        for note in endpoints:
            if start <= note['start_tick'] < end:
                marks.setdefault(note['start_tick']-start, set()).add((int(note['string']), note['fret']))
        if marks:
            marks = {at: sorted(pairs) for at, pairs in sorted(marks.items())}
            current['grips'] = [dict(e, grip=dict(e['grip'], _technique_marks=marks)) for e in row['grips']]
        measures.append(current)
    return dict(form, measures=measures, _technique_sources=sources)
