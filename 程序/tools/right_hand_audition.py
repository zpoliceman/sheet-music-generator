"""把整曲三条音轨放在同一原曲时间轴，谱面定位沿用工程实际速度表。"""
from pathlib import Path
import uuid

from accompaniment_analysis import SongClock
from guitar_variable_repeat import measure_timeline
from workspace_location import local_path


def song_audio(project, folder, identity, cache=None):
    voice = project['accepted_vocal_project']
    clock = SongClock(voice)
    sources = project['shared_analysis']['input_binding']['sources']
    urls = {}
    for role in ('vocals', 'mix'):
        source = sources.get(role, {})
        if role=='vocals' and 'vocal_cleanup_v38' in voice and cache is not None:
            from vocal_cleanup_v38 import audition, verify_music
            from accompaniment_export import synthesize
            import soundfile as sf
            from hashlib import sha256
            verify_music(voice)
            cache.mkdir(parents=True,exist_ok=True)
            for kind in ('vocals','melody'):
                digest = voice['vocal_cleanup_v38']['record']['digest']
                key = sha256((kind+digest).encode()).hexdigest()[:32]
                target = cache/(key+'.wav')
                origin = source.get('offset_seconds',0.) if kind=='vocals' else clock.audio_origin_seconds
                if not target.is_file():
                    temporary = cache/(uuid.uuid4().hex+'.wav')
                    try:
                        if kind=='melody':
                            from score_audio_delivery import melody_preview
                            synthesize(temporary,melody_preview(voice),voice)
                        else:
                            from instrumental_entry_gate import digest_file
                            path = local_path(source['path'])
                            if not path.is_file() and (folder/'audio/original_vocals.ogg').is_file():
                                urls[kind] = dict(url=f'/source/{identity}/audio/original_vocals.ogg',origin=0)
                                continue
                            if digest_file(path)!=source['sha256']:
                                raise ValueError('单人声试听原轨已变化')
                            raw,rate = sf.read(path,dtype='float32',always_2d=True)
                            sf.write(temporary,audition(raw,rate,origin,voice),rate,subtype='FLOAT')
                        temporary.replace(target)
                    finally:
                        temporary.unlink(missing_ok=True)
                urls[kind] = dict(url=f'/guitar-audio/{key}.wav',origin=origin)
        elif role == 'vocals' and (folder/'audio/original_vocals.ogg').is_file():
            urls[role] = {'url':f'/source/{identity}/audio/original_vocals.ogg', 'origin':0}
        elif role=='vocals' and 'vocal_cleanup_v38' in voice:
            # 存在删音决定时不可用原分轨替代清理后的试听副本。
            continue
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
