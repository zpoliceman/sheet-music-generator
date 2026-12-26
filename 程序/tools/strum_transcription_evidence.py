"""伴奏 3.7。仅 extract_evidence 打开分轨和四视图缓存，输出与拍轴无关。"""
import base64
import math
import os
import struct
import zlib

from harmony_v2_guitar import _digest
import vocal_guitar_strum_evidence as vocal
from vocal_guitar_strum_evidence import US, poly

VERSION = 1
EXTRACTOR_VERSION = 'strum-flux-2'
CONFIG = dict(window_us=20000, hop_us=4000, block_s=12, bands=[[100,5000],[100,420],[1200,4800]],
              peak_distance_us=52000, direction_radius_us=32000, context_us=400000,
              log_gain=10., history_frames=3)
_EVENT = struct.Struct('>qqBBBhHB')
_BINDINGS = ('input_binding_digest','source_bindings','cache_key','cache_sha256','model_policy_digest','coverage')


def config_digest():
    return _digest([EXTRACTOR_VERSION,CONFIG,_EVENT.format,poly.VIEWS,vocal._FAMILIES])


def events(record):
    data = base64.b64decode(record['events'],validate=True)
    inflater = zlib.decompressobj()
    raw = inflater.decompress(data)
    if not inflater.eof or inflater.unused_data or inflater.unconsumed_tail:
        raise ValueError('四视图音符压缩流不完整或有多余数据')
    if len(raw) != _EVENT.size * record['event_count']:
        raise ValueError('四视图音符记录长度不符')
    for a,z,p,family,program,pan,energy,mask in _EVENT.iter_unpack(raw):
        if not 0 < mask < 1 << len(poly.VIEWS):
            raise ValueError('四视图来源掩码不符')
        yield dict(start_us=a,end_us=z,pitch=p,family=vocal._FAMILIES[family],program=program,
                   pan=pan/10000,rel_e=energy/10000,views=[v for i,v in enumerate(poly.VIEWS) if mask & (1<<i)])


def pack_evidence(shared, bindings, payload, coverage, cleaned, peaks):
    rows = list(cleaned)
    compatible = vocal.pack_evidence(shared,bindings,payload,coverage,rows)
    packed = sorted((round(n['start']*US),round(n['end']*US),n['pitch'],vocal._FAMILIES.index(n['family']),
                     n['program'],round(n['pan']*10000),round(n['rel_e']*10000),
                     sum(1<<poly.VIEWS.index(v) for v in set(n['views']))) for n in rows if vocal._pitched(n))
    data = b''.join(_EVENT.pack(*r) for r in packed)
    result = dict(version=VERSION,extractor_version=EXTRACTOR_VERSION,config_digest=config_digest(),
                  **{k:compatible[k] for k in _BINDINGS},vocal_evidence_digest=compatible['digest'],
                  events=base64.b64encode(zlib.compress(data,9)).decode('ascii'),event_count=len(packed),
                  peaks=sorted(peaks,key=lambda p:p['time_us']))
    result['digest'] = _digest(result)
    validate_evidence(result,shared,compatible)
    return result,compatible


def validate_evidence(record,shared,compatible,instrumental=None):
    vocal.validate_evidence(compatible,shared,instrumental)
    try:
        if (type(record['version']) is not int or record['version']!=VERSION
                or type(record['event_count']) is not int or not isinstance(record['peaks'],list)
                or record['extractor_version']!=EXTRACTOR_VERSION or record['config_digest']!=config_digest()
                or record['vocal_evidence_digest']!=compatible['digest']
                or any(record[k]!=compatible[k] for k in _BINDINGS)
                or record['digest']!=_digest({k:v for k,v in record.items() if k!='digest'})):
            raise ValueError('逐声扫弦证据、配置或录音绑定不符')
        lo,hi = (record['coverage'][k] for k in ('start_us','end_us'))
        last = lo
        projected = []
        for n in events(record):
            t = n['start_us']
            if not last<=t<hi or n['end_us']<=t:
                raise ValueError('四视图起止时间或顺序不符')
            projected.append((t,n['pitch'],vocal._FAMILIES.index(n['family']),n['program'],
                              round(n['pan']*10000),round(n['rel_e']*10000),len(n['views'])))
            last = t
        if sorted(projected)!=list(vocal._unpack(compatible)):
            raise ValueError('完整多乐器资格统计与逐声音符不符')
        last = lo-1
        for p in record['peaks']:
            if (type(p['time_us']) is not int or not last<p['time_us']<hi
                    or type(p['high_minus_low_us']) is not int or abs(p['pan'])>1
                    or any(not math.isfinite(p[k]) or p[k]<0 for k in
                           ('raw_flux','raw_energy','strength','prominence','high_low_ratio',
                            'drum_ratio','decay','reexcitation','acc_strength'))
                    or not math.isfinite(p['pan'])):
                raise ValueError('波形起音峰数值或顺序不符')
            last = p['time_us']
    except (TypeError,KeyError,IndexError,struct.error,zlib.error,OverflowError) as exc:
        raise ValueError('逐声扫弦证据不完整') from exc


def _features(binding,start,stop):
    import numpy as np
    import soundfile as sf
    from scipy.fft import rfft,rfftfreq
    from scipy.ndimage import maximum_filter1d
    # 所有分轨各自加一次偏移，不依赖录音的采样率或声道数。
    with sf.SoundFile(binding['path']) as f:
        rate = f.samplerate
        win,hop = (round(rate*CONFIG[k]/US) for k in ('window_us','hop_us'))
        offset = binding.get('offset_seconds',0.)
        # 各分析块共用分轨起点的帧网格，避免重叠区两次计算同一个峰时差一帧。
        first = max(0,round((start-offset)*rate)//hop*hop)
        count = round((stop-offset)*rate)-first
        if count<win or first>=len(f):
            return None
        f.seek(first)
        x = f.read(count,dtype='float32',always_2d=True)
    if len(x)<win:
        return None
    frames = np.lib.stride_tricks.sliding_window_view(x,win,axis=0)[::hop]
    spectrum = np.abs(rfft(frames*np.hanning(win).astype('float32'),axis=-1))/win
    freq = rfftfreq(win,1/rate)
    bands = [(freq>=a)&(freq<=z) for a,z in CONFIG['bands']]
    stereo = np.sqrt((spectrum[:,:,bands[0]]**2).sum(axis=2))
    pan = (stereo[:,-1]-stereo[:,0])/(stereo[:,-1]+stereo[:,0]+1e-8)
    spec = np.sqrt((spectrum**2).mean(axis=1))
    energy = np.array([np.linalg.norm(spec[:,b],axis=1) for b in bands])
    # 每个频点只与此前三帧的最大值比较。先压缩强基频，再累加各频点的正向变化。
    log_spec = np.log1p(CONFIG['log_gain']*spec)
    history = CONFIG['history_frames']
    prior = maximum_filter1d(log_spec,history,axis=0,origin=history//2,mode='nearest')
    rise = np.zeros_like(log_spec)
    rise[1:] = np.maximum(0.,log_spec[1:]-prior[:-1])
    flux = np.array([rise[:,b].sum(axis=1) for b in bands])
    times = offset+(first+np.arange(len(spec))*hop+win/2)/rate
    return times,energy,flux,pan


def waveform_peaks(bindings,start,end):
    import numpy as np
    from scipy.signal import find_peaks
    from scipy.ndimage import median_filter,maximum_filter1d
    cfg = CONFIG
    hop = cfg['hop_us']
    radius = cfg['direction_radius_us']//hop
    context = cfg['context_us']//hop
    padding = (cfg['context_us']+cfg['peak_distance_us']+cfg['window_us']+cfg['history_frames']*hop)/US
    left = start
    while left<end:
        right = min(end,left+cfg['block_s'])
        tracks = {k:_features(bindings[k],left-padding,right+padding)
                  for k in ('other','accompaniment','drums') if k in bindings}
        primary = tracks['other'] or tracks['accompaniment']
        if primary is None:
            left = right
            continue
        times,energy,flux,pan = primary
        def aligned(key):
            src = tracks.get(key)
            if src is None:
                return np.zeros_like(times)
            return np.interp(times,src[0],maximum_filter1d(src[2][0],7),left=0,right=0)
        drums,acc = aligned('drums'),aligned('accompaniment')
        baseline = median_filter(flux[0],2*context+1)
        # 用本地底噪和振幅归一化，避免持续失真被当成一串轻扫。
        norm = baseline + .025*median_filter(energy[0],2*context+1) + 1e-6
        indices,props = find_peaks(flux[0],distance=cfg['peak_distance_us']//hop,
                                   prominence=.5*norm,wlen=2*context+1)
        for i,prom in zip(indices,props['prominences']):
            if not left<=times[i]<right:
                continue
            a,z = max(0,i-radius), min(i+radius+1,len(times))
            low,high = [a+int(np.argmax(f[a:z])) for f in flux[1:]]
            before = float(energy[0,max(i-6,0)])
            peak = float(energy[0,i:z].max())+1e-7
            post = float(energy[0,min(i+15,len(times)-1)])
            def value(x):
                return round(float(x),6)
            yield dict(time_us=round(float(times[i])*US),raw_flux=float(flux[0,i]),
                       raw_energy=float(energy[0,i:z].max()),strength=value(flux[0,i]/norm[i]),
                       prominence=value(prom/norm[i]),high_minus_low_us=round(float(times[high]-times[low])*US),
                       high_low_ratio=value(energy[2,i:z].max()/(energy[1,i:z].max()+1e-7)),
                       drum_ratio=value(drums[i]/(flux[0,i]+1e-7)),pan=value(pan[i]),
                       decay=value(post/peak),reexcitation=value(peak/(before+1e-6)),
                       acc_strength=value(acc[i]/norm[i]))
        left = right


def extract_evidence(shared,*,source_dir=None,cache_dir=None,expected_sha256=None,observe=None):
    bindings = vocal.resolve_sources(shared,None,source_dir)
    if not {'other','accompaniment'}<=bindings.keys():
        raise ValueError('逐声扫弦需要其他乐器轨和伴奏轨')
    payload = poly.load_ymt3_cache(bindings,None if cache_dir is False else cache_dir,
                                   expected_sha256=os.environ.get('SMG_YOURMT3_EXPECTED') or expected_sha256)
    if not payload:
        raise ValueError('逐声扫弦缺少已绑定的四视图缓存')
    start = bindings['other']['offset_seconds']
    end = start+payload['duration_seconds']
    coverage = dict(start_us=round(start*US),end_us=round(end*US))
    if observe is not None:
        observe(shared,bindings,payload,coverage)
    return pack_evidence(shared,bindings,payload,coverage,
                         vocal._clean(payload,bindings,start,end),waveform_peaks(bindings,start,end))


def capture_acoustic_v311(vocal_project, shared, observations, source_dir=None):
    """Measure the protocol 8 supplement once the score clock is available."""
    from accompaniment_observations_v311 import extract_acoustic_v311

    return extract_acoustic_v311(vocal_project, shared, observations, source_dir)
