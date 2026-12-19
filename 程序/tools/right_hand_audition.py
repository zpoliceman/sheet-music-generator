"""把整曲三条音轨放在同一原曲时间轴，谱面定位沿用工程实际速度表。"""
from pathlib import Path
import uuid

from accompaniment_analysis import SongClock
from guitar_variable_repeat import measure_timeline
from workspace_location import local_path


def song_audio(project, folder, identity):
    voice = project['accepted_vocal_project']
    clock = SongClock(voice)
    sources = project['shared_analysis']['input_binding']['sources']
    urls = {}
    for role in ('vocals', 'mix'):
        source = sources.get(role, {})
        if role == 'vocals' and (folder/'audio/original_vocals.ogg').is_file():
            urls[role] = {'url':f'/source/{identity}/audio/original_vocals.ogg', 'origin':0}
        elif source.get('path') and local_path(source['path']).is_file():
            urls[role] = {'url':f'/recording/{identity}/{role}', 'origin':source.get('offset_seconds', 0)}
    return {'tracks':urls, 'duration':sources['mix']['duration_seconds'],
            'clock':[[round((k['quarter'] - clock.origin)*480, 6), k['seconds']] for k in voice['timing']['knots']],
            'measures':[[r['start_tick'], r['end_tick']] for r in measure_timeline(project)]}


def full_guitar(revised, folder, identity, cache, key, changed):
    from hashlib import sha256
    from score_audio_delivery import PLAYBACK_DYNAMICS_VERSION
    key = sha256(f'{PLAYBACK_DYNAMICS_VERSION}:{key}'.encode()).hexdigest()[:32]
    from accompaniment_export import synthesize
    clock = SongClock(revised['accepted_vocal_project'])
    cache.mkdir(parents=True, exist_ok=True)
    target = cache/(key+'.wav')
    if not target.is_file():
        temporary = cache/(uuid.uuid4().hex+'.wav')
        try:
            guitar = dict(revised['arrangements']['guitar'],
                          playback_sections=revised.get('shared_analysis', {}).get('sections', ()))
            synthesize(temporary, guitar, revised['accepted_vocal_project'])
            if not target.exists():
                temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    return {'url':f'/guitar-audio/{key}.wav', 'origin':clock.audio_origin_seconds}
