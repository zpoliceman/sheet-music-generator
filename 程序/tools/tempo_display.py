"""Display-only reference tempo; never changes the performed tempo map."""
import math
import re
import statistics


def _positive_number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def reference_quarter_tempo(project):
    timing = project.get('timing', {})
    value = timing.get('steady_tempo_bpm')
    if _positive_number(value):
        return float(value)
    knots = timing.get('knots', [])
    if len(knots) >= 2:
        periods = []
        for a, b in zip(knots, knots[1:]):
            seconds = b['seconds'] - a['seconds']
            quarters = b['quarter'] - a['quarter']
            if not _positive_number(seconds) or not _positive_number(quarters):
                raise ValueError('参考速度所用拍点必须严格递增。')
            periods.append(seconds / quarters)
        return 60. / statistics.median(periods)
    from metrical_timing import selected_quarter_tempo
    value = selected_quarter_tempo(project)
    if not _positive_number(value):
        raise ValueError('缺少可用的四分音符参考速度，无法标注谱头。')
    return float(value)


def reference_tempo_caption(project):
    return f'参考速度 ♩≈{reference_quarter_tempo(project):.0f}'


def reviewed_tempo_text(vocal, bar):
    """在人耳确认、逐拍定位过的小节标出可测的连续渐慢。"""
    if bar.get('listening_expression'):
        return bar['listening_expression']
    for section in vocal.get('first_source_meter_correction', {}).get('listening_sections', []):
        times = section.get('performed_beats', {}).get(str(bar['start_seconds']))
        if not times or len(times) < 2:
            continue
        beats = [bar['start_seconds'], *times, bar['end_seconds']]
        durations = [b-a for a,b in zip(beats, beats[1:])]
        if all(b>a for a,b in zip(durations, durations[1:])) and durations[-1] >= 1.5*durations[0]:
            return '渐慢'
    return ''


def opening_meter(project):
    timing = project['timing']
    if project.get('first_source_meter_correction', {}).get('listening_sections'):
        return next((bar['meter'] for bar in timing['measure_timeline'] if not bar['pickup']), timing['meter'])
    return timing['meter']


_NUMBER = r'[0-9]+(?:\.[0-9]+)?'
_TEMPO = re.compile(
    r'(?:参考速度\s*)?(?:起始\s*)?♩\s*[=≈]\s*' + _NUMBER
    + r'(?:\s*（速度随原曲变化）)?'
    + r'|四分音符\s*(?:约|[=≈])?\s*' + _NUMBER + r'(?:\s*/\s*分)?')
_HEADER = re.compile(r'(<h1\b[^>]*>.*?</h1>\s*<p\b[^>]*>)(.*?)(</p>)', re.DOTALL)


def refresh_tempo_caption_in_html(page, project):
    """Refresh only the first score metadata paragraph in an isolated copy."""
    match = _HEADER.search(page)
    if match is None:
        raise ValueError('网页缺少谱头信息，无法只更新参考速度。')
    metadata, count = _TEMPO.subn(lambda _: reference_tempo_caption(project), match.group(2))
    if count != 1:
        raise ValueError('网页谱头的速度标注数量不明确，停止更新。')
    return page[:match.start(2)] + metadata + page[match.end(2):]
