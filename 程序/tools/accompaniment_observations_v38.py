"""协议 5 的源时间轴。只有 capture 和 measure_vocal 访问原分轨。"""
from collections import defaultdict
from math import log10
from pathlib import Path

import numpy as np
import soundfile as sf

from harmony_v2_guitar import _digest
from instrumental_entry_gate import checked_path, digest_file
import polyphonic_ir_v3 as poly

US = 1_000_000
VERSION = 'four-view-1'


def sealed(**fields):
    return dict(**fields, digest=_digest(fields))


def check(record):
    if not isinstance(record, dict) or record.get('digest') != _digest(
            {k:v for k,v in record.items() if k != 'digest'}):
        raise ValueError('协议 5 资料摘要不符')


def bindings(shared):
    return {k:dict(sha256=v['sha256'], offset_seconds=float(v.get('offset_seconds', 0)))
            for k,v in shared['input_binding']['sources'].items()
            if k in ('other','accompaniment','vocals','bass','drums')}


def _samples(f, offset, a, z):
    start = round((a-offset)*f.samplerate)
    stop = round((z-offset)*f.samplerate)
    if start < 0 or stop > f.frames or stop-start < 32:
        return None
    f.seek(start)
    return f.read(stop-start, dtype='float32', always_2d=True).mean(axis=1)


def _db(power):
    return 10*log10(max(1e-12, float(power)))


def _band(samples, rate, pitch):
    # 分开测量基频与泛音附近的功率，和相邻频带比较以排除宽带风声。
    if samples is None:
        return -120., -120., 0.
    n = len(samples)
    p = np.abs(np.fft.rfft(samples*np.hanning(n)))**2 / n**2
    hz = 440 * 2**((pitch-69)/12)
    bins = np.arange(1,5)*hz*n/rate
    indices = np.rint(bins).astype(int)
    indices = [i for i in indices if 1<i<len(p)-5]
    peaks = [max(p[i-1:i+2]) for i in indices]
    noise = [np.mean(p[max(1,i-5):i+6]) for i in indices]
    return _db(np.mean(samples**2)), _db(sum(peaks)), _db(sum(peaks))-_db(sum(noise))


def _support(f, offset, row):
    a,z,p = row['start'],row['end'],row['pitch']
    def window(t):
        return _band(_samples(f,offset,t,t+.096),f.samplerate,p)
    before = window(a-.10)
    head = window(a)
    tail = window(max(a,min(z-.096,a+.32)))
    return dict(level_db=round(head[0],2), band_db=round(head[1],2),
                rise_db=round(head[1]-before[1],2), contrast_db=round(head[2],2),
                sustain_db=round(tail[1],2))


def _silence(f,offset):
    """按 20 毫秒短窗记录接近数字静音的连续区间，不用固定拍长推断骤停。"""
    width = round(.02*f.samplerate)
    start = None
    frame = 0
    f.seek(0)
    while True:
        data = f.read(500*width,dtype='float32',always_2d=True)
        count = len(data)//width
        if not count:
            break
        powers = np.mean(data[:count*width].reshape(count,-1)**2,axis=1)
        for power in powers:
            if power<=1e-9:
                if start is None:
                    start = frame
            elif start is not None:
                if frame-start>=.30*f.samplerate:
                    yield [round((start/f.samplerate+offset)*US),round((frame/f.samplerate+offset)*US)]
                start = None
            frame += width
    if start is not None and frame-start>=.30*f.samplerate:
        yield [round((start/f.samplerate+offset)*US),round((frame/f.samplerate+offset)*US)]


def capture(shared, sources, payload, coverage):
    """在 _clean 前按同音同次攻击聚类。保留各视图原始时间和乐器分类。"""
    groups = defaultdict(list)
    for r in sorted(poly.song_observations(payload,sources),
                    key=lambda x:(x['start'],x['pitch'],x['view'])):
        key = (r['pitch'],r['family'] in poly.NON_PITCHED_FAMILIES)
        clusters = groups[key]
        if not clusters or r['start']-clusters[-1][0]['start'] > .042 or any(
                v['view']==r['view'] for v in clusters[-1]):
            clusters.append([])
        clusters[-1].append(r)
    events = []
    from contextlib import ExitStack
    with ExitStack() as stack:
        files = {k:stack.enter_context(sf.SoundFile(sources[k]['path'])) for k in ('other','accompaniment')}
        quiet = list(_silence(files['accompaniment'],sources['accompaniment']['offset_seconds']))
        for group in sorted((c for rows in groups.values() for c in rows),
                            key=lambda c:(c[0]['start'],c[0]['pitch'])):
            families = [v['family'] for v in group]
            family = max(families,key=families.count)
            row = next(r for r in group if r['family']==family)
            source = 'other' if any(r['view']!='acc_mid' for r in group) else 'accompaniment'
            proof = _support(files[source],sources[source]['offset_seconds'],row)
            events.append(dict(id=len(events),start_us=round(row['start']*US),
                               end_us=round(max(r['end'] for r in group)*US),pitch=row['pitch'],
                               family=family,source=source,views=[r['view'] for r in group],
                               candidates=[[r['view'],round(r['start']*US),round(r['end']*US),
                                            r['family'],r['program']] for r in group],**proof))
    ranges = {}
    for view in poly.VIEWS:
        stem = 'accompaniment' if view=='acc_mid' else 'other'
        start = sources[stem]['offset_seconds']
        ranges[view] = dict(start_us=round(start*US),end_us=round((start+payload['duration_seconds'])*US))
    return sealed(version=VERSION,source_bindings=bindings(shared),view_coverage=ranges,quiet_us=quiet,
                  input_binding_digest=_digest(shared['input_binding']),coverage=coverage,
                  cache_key=payload['key'],cache_sha256=payload['cache_sha256'],
                  views=list(poly.VIEWS),events=events)


def validate(record, shared, full):
    check(record)
    if (record['version']!=VERSION or record['source_bindings']!=bindings(shared)
            or record['views']!=list(poly.VIEWS)
            or any(record[k]!=full[k] for k in ('cache_key','cache_sha256','coverage','input_binding_digest'))):
        raise ValueError('全曲观测与原分轨、四视图缓存或覆盖区间不符')


def project(record, clock):
    for r in record['events']:
        yield dict(r,start_tick=round(clock.tick(r['start_us']/US)),
                   end_tick=round(clock.tick(r['end_us']/US)))


def _track(shared, key, source_dir):
    from workspace_location import local_path
    spec = shared['input_binding']['sources'][key]
    path = checked_path(Path(source_dir or '.') / local_path(spec['path']))
    if digest_file(path)!=spec['sha256']:
        raise ValueError('人声清理分轨已变化 '+key)
    return sf.SoundFile(path)


def measure_vocal(vocal, shared, record, source_dir):
    """使用同一段源时间，按各轨偏移和采样率分别定位。"""
    results = {}
    sources = record['source_bindings']
    with _track(shared,'vocals',source_dir) as voice, _track(shared,'accompaniment',source_dir) as backing:
        for note in vocal['quantized_notes']:
            a,z = note['start_seconds'],note['end_seconds']
            pitch = note['pitch_midi']
            def features(f,k):
                x = _samples(f,sources[k]['offset_seconds'],a,z)
                if x is None or pitch is None:
                    return None
                level,band,_ = _band(x[:round(f.samplerate*.15)],f.samplerate,pitch)
                return _db(np.mean(x*x)),band-level
            v,b = features(voice,'vocals'),features(backing,'accompaniment')
            refs = [r['id'] for r in record['events'] if r['start_us']<z*US and a*US<r['end_us']
                    and r['family'] not in poly.NON_PITCHED_FAMILIES and pitch is not None
                    and abs(r['pitch']-pitch) in (0,12,24) and r['band_db']>-85]
            results[note['id']] = dict(start_us=round(a*US),end_us=round(z*US),
                    voice_db=round(v[0],2) if v else None,backing_db=round(b[0],2) if b else None,
                    relative_db=round(v[0]-b[0],2) if v and b else None,
                    independence_db=round(v[1]-b[1],2) if v and b else None,leak_refs=refs)
    return results
