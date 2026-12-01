"""Build listening work from actual source-clock flags and the recording's answered intervals."""
import json
from pathlib import Path
from listening_meter_projection import grid_id

RECEIPTS = Path(__file__).resolve().parents[1] / 'config/listening_clock_receipts.json'


def union(ranges):
    merged=[]
    for a,b in sorted(ranges):
        if b<=a:
            continue
        if merged and a<=merged[-1][1]+1e-6:
            merged[-1][1]=max(merged[-1][1],b)
        else:
            merged.append([a,b])
    return merged


def subtract(ranges, covered):
    result=[]
    for a,b in union(ranges):
        for left,right in union(covered):
            if right<=a:
                continue
            if left>=b:
                break
            if left>a:
                result.append([a,left])
            a=max(a,right)
        if a<b-1e-6:
            result.append([a,b])
    return result


def pending(vocal, receipts=None, release_evidence=None):
    timing=vocal['timing']
    digest=grid_id(timing.get('measure_timeline',[]))
    mix=vocal.get('inputs',{}).get('mix_audio_sha256')
    receipts=(json.loads(RECEIPTS.read_bytes()) if RECEIPTS.is_file() else {}) if receipts is None else receipts
    source=receipts.get(mix,{})
    projected=timing.get('listening_projection') or {}
    same_projection=(projected.get('output_grid')==digest and
                     projected.get('input_grid')==source.get('grid_sha256') and bool(source))
    if source.get('grid_sha256')==digest or same_projection:
        ranges=source['flagged']
        covered=source['settled']
    else:
        flags=timing.get('source_rhythm_review',{}).get('issues',[])
        ranges=[[f['start_seconds'],f['end_seconds']] for f in flags
                if isinstance(f,dict) and isinstance(f.get('start_seconds'),(int,float)) and isinstance(f.get('end_seconds'),(int,float))]
        covered=[]
    for source in (release_evidence or {}).values():
        candidates=source.get('unconfirmed_release_attacks',[]) if isinstance(source,dict) else []
        if candidates:
            ranges=[*ranges,[min(candidates)-.15,max(candidates)+.15]]
    spans=subtract(ranges,covered)
    return {'mix_sha256':mix,'grid_sha256':digest,'remaining_ranges':spans,'range_count':len(spans),
            'prompt':'听这一段的小节第一拍。哪条小节线需要移到哪个字或哪个重音？'}
