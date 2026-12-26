"""演唱右手的原曲起音记录。只有 extract_evidence 读取音轨和四视图缓存。"""
from base64 import b64decode, b64encode
from bisect import bisect_left
from collections import Counter
from math import isfinite
import os
import struct

from accompaniment_analysis import CHORD_TYPES, SongClock
from accompaniment_arrange import TUNING
from harmony_v2_guitar import _digest
from instrumental_entry_gate import resolve_sources
import polyphonic_ir_v3 as poly

VERSION = 1
EXTRACTOR_VERSION = 'ymt3-clean-3.3-v1'
# 按固定字节序保存。每条 16 字节，避免工程缩进和重复键名放大整曲观测。
# 原曲微秒、音高、音色族、音色编号、声像与相对能量（万分之一）、视图数。
_EVENT = struct.Struct('>qBBBhHB')
_FAMILIES = ('guitar', 'piano', 'strings_ensemble', 'wind_brass', 'synth_lead',
             'chromatic_percussion', 'other', 'synth_pad', 'organ', 'bass')
US = 1_000_000
PROJECTION = dict(cluster_us=48000, pan_threshold=.20, side_fraction=.65,
                  min_coverage=.70, min_ticks=480, min_side_notes=3)


def _pitched(row):
    return (not row.get('is_drum') and not row.get('percussive_artifact')
            and row['family'] not in poly.NON_PITCHED_FAMILIES and row['program'] < 112)


def _sources(bindings):
    return {name: dict(sha256=bindings[name]['sha256'],
                       offset_seconds=float(bindings[name].get('offset_seconds', 0.)))
            for name in ('other', 'accompaniment', 'drums') if name in bindings}


def _model(sources):
    return poly.cache_policy(sources['other']['sha256'], sources['accompaniment']['sha256'])


def pack_evidence(shared, bindings, payload, coverage, events):
    sources = _sources(bindings)
    rows = sorted((round(n['start']*US), n['pitch'], _FAMILIES.index(n['family']), n['program'],
                   round(n['pan']*10000), round(n['rel_e']*10000), len(n['views']))
                  for n in events if _pitched(n))
    record = dict(version=VERSION, extractor_version=EXTRACTOR_VERSION,
                  input_binding_digest=_digest(shared['input_binding']), source_bindings=sources,
                  cache_key=payload['key'], cache_sha256=payload['cache_sha256'],
                  model_policy_digest=_digest(_model(sources)), coverage=coverage,
                  events=b64encode(b''.join(_EVENT.pack(*r) for r in rows)).decode('ascii'))
    record['digest'] = _digest(record)
    validate_evidence(record, shared)
    return record


def _unpack(record):
    data = b64decode(record['events'], validate=True)
    if len(data) % _EVENT.size or b64encode(data).decode('ascii') != record['events']:
        raise ValueError('起音记录格式不符')
    return _EVENT.iter_unpack(data)


def observations(record):
    for us, pitch, family, program, pan, energy, views in _unpack(record):
        yield dict(time_us=us, pitch=pitch, family=_FAMILIES[family], program=program,
                   pan=pan/10000, rel_e=energy/10000, views_count=views)


def _sha(s):
    return isinstance(s, str) and len(s) == 64 and all(c in '0123456789abcdef' for c in s)


def validate_evidence(record, shared, instrumental=None):
    """重新计算内容、来源、模型和缓存标识。离线只比较已绑定的摘要。"""
    if (not isinstance(record, dict) or type(record.get('version')) is not int
            or record['version'] != VERSION or record.get('extractor_version') != EXTRACTOR_VERSION
            or record.get('digest') != _digest({k:v for k,v in record.items() if k != 'digest'})):
        raise ValueError('演唱扫弦证据缺失、版本错误或内容摘要不符')
    try:
        binding = shared['input_binding']
        sources = record['source_bindings']
        model = _model(sources)
        supplied = binding['sources']
        if (record['input_binding_digest'] != _digest(binding)
                or not set(sources) <= supplied.keys()
                or _sources({k:supplied[k] for k in sources}) != sources
                or any(not _sha(s['sha256']) or not isfinite(s['offset_seconds']) for s in sources.values())
                or record['cache_key'] != poly.cache_key(model) or not _sha(record['cache_sha256'])
                or record['model_policy_digest'] != _digest(model)):
            raise ValueError('演唱扫弦来源、模型或缓存不符')
        if instrumental is not None:
            melody = instrumental['melody']
            ir, cache = melody['polyphonic_ir'], melody['bindings']['cache']
            if (instrumental['input_binding_digest'] != record['input_binding_digest']
                    or any(_sources(s) != sources for s in (instrumental['gate']['source_bindings'],
                                                            melody['bindings']['audio']))
                    or any(x[k] != record[k] for x in (ir, cache) for k in ('cache_key','cache_sha256'))
                    or any(x['source_backend'] != 'polyphonic_v3_ymt3' for x in (ir, cache))):
                raise ValueError('演唱扫弦与器乐声部的音轨或转录缓存不同')
        lo, hi = record['coverage']['start_us'], record['coverage']['end_us']
        if (type(lo) is not int or type(hi) is not int or lo >= hi
                or lo != round(sources['other']['offset_seconds']*US)):
            raise ValueError('演唱扫弦取样范围错误')
        last = ()
        for row in _unpack(record):
            us, pitch, family, program, pan, energy, views = row
            if (row < last or not lo <= us < hi or pitch > 127 or family >= len(_FAMILIES)
                    or program >= 112 or abs(pan)>10000 or not 1 <= views <= len(poly.VIEWS)):
                raise ValueError('演唱扫弦起音顺序或数值错误')
            last = row
    except (AttributeError, TypeError, KeyError, OverflowError, struct.error) as exc:
        raise ValueError('演唱扫弦来源或起音记录不完整') from exc


def _clean(payload, bindings, start, end):
    rows = sorted((r for r in poly.song_observations(payload, bindings)
                   if _pitched(r) and start <= r['start'] < end), key=lambda r:r['start'])
    times = [r['start'] for r in rows]
    other = bindings['other']
    # 分块限制立体声频谱内存。两端重叠远大于 55 ms 同音去重窗，只收簇代表落在本块的事件。
    left = start
    while left < end:
        right = min(left+12., end)
        chunk = rows[bisect_left(times,left-.5):bisect_left(times,right+.5)]
        if chunk:
            spec = poly.StereoAnalyzer(other['path'], start, left-.5, right+.5, drums=bindings.get('drums'))
            cleaned = poly.build_clean_events(chunk, spec, voice_policy_version='3.3')
            for n in cleaned:
                if left <= n['start'] < right and _pitched(n) and spec.covers(n['start']):
                    yield n
            del spec
        left = right


def extract_evidence(shared, *, source_dir=None, cache_dir=None, expected_sha256=None):
    bindings = resolve_sources(shared, None, source_dir)
    if not {'other','accompaniment'} <= bindings.keys():
        raise ValueError('演唱扫弦需要其他乐器轨和伴奏轨')
    expected = os.environ.get('SMG_YOURMT3_EXPECTED') or expected_sha256
    payload = poly.load_ymt3_cache(bindings, None if cache_dir is False else cache_dir,
                                   expected_sha256=expected)
    if not payload:
        raise ValueError('演唱扫弦缺少已绑定的 YourMT3+ 四视图缓存')
    start = bindings['other']['offset_seconds']
    end = start + payload['duration_seconds']
    return pack_evidence(shared, bindings, payload, dict(start_us=round(start*US), end_us=round(end*US)),
                         _clean(payload, bindings, start, end))


def _onset_clusters(events):
    """按簇首计时，48 毫秒内连续出现的同音只占一个位置。"""
    group = []
    for n in sorted(events, key=lambda r:(r['time_us'], r['pitch'])):
        if group and n['time_us']-group[0]['time_us'] > PROJECTION['cluster_us']:
            yield group
            group = []
        group.append(n)
    if group:
        yield group


def _streams(events):
    """同侧的吉他与其余乐器共用分母。两把独立的吉他也不能拼出一个虚假的三音簇。"""
    threshold = PROJECTION['pan_threshold']
    left = [n for n in events if n['pan'] <= -threshold]
    right = [n for n in events if n['pan'] >= threshold]
    guitar = [n for n in events if n['family']=='guitar']
    total_other = len(events)-len(guitar)
    if min(len(left),len(right)) >= PROJECTION['min_side_notes']:
        fraction = PROJECTION['side_fraction']
        l = [n for n in left if n['family']=='guitar']
        r = [n for n in right if n['family']=='guitar']
        for side,notes,current,opposite in (('left',left,l,len(right)-len(r)),
                                            ('right',right,r,len(left)-len(l))):
            if (len(current) >= max(PROJECTION['min_side_notes'],fraction*len(guitar))
                    and opposite >= max(PROJECTION['min_side_notes'],fraction*total_other)):
                return notes, side, [current]
        if min(len(l),len(r)) >= PROJECTION['min_side_notes'] and len(l)+len(r)>=fraction*len(guitar):
            middle = [n for n in guitar if abs(n['pan'])<threshold]
            return events, 'split', [l,middle,r]
    return events, 'mix', [guitar]


def _sounding(event):
    # harmony_v2 的 root_pc 已含变调夹。只有按指型取音时才加 capo。
    if not event or event.get('sounding_name') == 'N.C.':
        return set()
    if event.get('root_pc') is not None and event.get('quality') in CHORD_TYPES:
        notes = {(event['root_pc']+i)%12 for i in CHORD_TYPES[event['quality']]}
        if event.get('bass_pc') is not None:
            notes.add(event['bass_pc'])
        return notes
    return {(TUNING[int(s)]+f+event.get('capo',0))%12
            for s,f in event.get('frets',{}).items() if f>=0}


def _counts(events):
    return Counter('strings' if n['family']=='strings_ensemble' else n['family'] for n in events)


def statistics_for_bar(bar, harmony, events, coverage):
    start = bar['start_tick']
    ranges = bar.get('ranges', [[start,bar['end_tick']]])
    length = sum(b-a for a,b in ranges)
    covered = sum(max(0.,min(b,coverage[1])-max(a,coverage[0])) for a,b in ranges)
    selected, side, streams = _streams(events)
    counts, mix = _counts(selected), _counts(events)
    groups = [g for notes in streams for g in _onset_clusters(notes)]
    ge3, match, tested, onsets = 0, 0, 0, []
    for cluster in groups:
        pitches = {n['pitch'] for n in cluster}
        if len(pitches) < 2:
            continue
        tick = cluster[0]['tick']
        onsets.append(tick)
        ge3 += int(len(pitches)>=3)
        chord = next((e for e in harmony['events'] if e['at'] <= tick-start < e['end_at']), None)
        pcs = _sounding(chord)
        match += sum(p%12 in pcs for p in pitches)
        tested += len(pitches)
    result = dict(measure=bar['measure'], stream=side, editable_ticks=length, covered_ticks=round(covered,3),
                  valid=covered >= PROJECTION['min_ticks'] and covered >= length*PROJECTION['min_coverage'],
                  mix_count=len(events), event_count=len(selected), guitar_clusters=len(groups),
                  ge2=len(onsets), ge3=ge3, match=match, tested=tested, onsets=sorted(onsets))
    for family in ('guitar','piano','strings'):
        result[family+'_count'] = counts[family]
        result['mix_'+family+'_count'] = mix[family]
        if family != 'guitar':
            notes = [n for n in events if n['family']==('strings_ensemble' if family=='strings' else family)]
            result[family+'_ge3'] = sum(len({n['pitch'] for n in g})>=3 for g in _onset_clusters(notes))
    result.update(metrics([result]))
    return result


def metrics(rows):
    def total(k):
        return sum(r[k] for r in rows)
    notes, clusters = max(1,total('event_count')), max(1,total('guitar_clusters'))
    families = ('guitar','piano','strings')
    return dict(**{f+'_share':round(total(f+'_count')/notes,4) for f in families},
                **{'mix_'+f+'_share':round(total('mix_'+f+'_count')/max(1,total('mix_count')),4) for f in families},
                ge3_per_4beat=round(total('ge3')*1920/max(1,total('editable_ticks')),4),
                r3=round(total('ge3')/clusters,4), r2=round(total('ge2')/clusters,4),
                chord_match=round(total('match')/max(1,total('tested')),4))


def project_bars(project, bars, evidence):
    """按当前拍轴和可编辑半开区间取音。重划后无需原音频或旧小节编号。"""
    clock = SongClock(project['accepted_vocal_project'])
    coverage = [clock.tick(evidence['coverage'][k]/US) for k in ('start_us','end_us')]
    events = [dict(n, tick=round(clock.tick(n['time_us']/US), 3)) for n in observations(evidence)]
    times = [n['tick'] for n in events]
    harmony = project['harmony_v2']['measures']
    result = []
    for bar in bars:
        ranges = bar.get('ranges', [[bar['start_tick'],bar['end_tick']]])
        local = [n for a,b in ranges for n in events[bisect_left(times,a):bisect_left(times,b)]]
        result.append(statistics_for_bar(bar,harmony[bar['measure']-1],local,coverage))
    return result
