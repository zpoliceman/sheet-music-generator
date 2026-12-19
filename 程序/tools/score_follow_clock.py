"""Recording time and MIDI time share exactly one accepted vocal clock."""
import soundfile as sf

from accompaniment_analysis import SongClock
from piano_v2_source import check_midi, _harmony
from score_audio_delivery import audio_frames, SAMPLE_RATE


def audio_seconds(clock, tick):
    return clock.seconds(tick) - clock.audio_origin_seconds


def midi_seconds(clock, tick):
    return clock.seconds(tick) - clock.seconds(0)


def audit(project, bars, paths, full_recording=False):
    clock = SongClock(project['accepted_vocal_project'])
    midi = {part: check_midi(paths[part+'_midi'].read_bytes(), clock, bars)
            for part in ('guitar', 'piano')}
    for stats in midi.values():
        stats['meters'] = list(map(list,stats['meters']))
    streams = [sf.info(str(p)) for role, p in paths.items() if role.endswith('_audio')]
    if len(streams) != 5 or len({(s.samplerate, s.channels, s.frames) for s in streams}) != 1:
        raise ValueError('五轨采样率、声道或帧数不同')
    s = streams[0]
    if s.samplerate != SAMPLE_RATE or s.frames != audio_frames(clock, full_recording=full_recording):
        raise ValueError(f'音频长度与工程不符 {s.frames} / {audio_frames(clock, full_recording=full_recording)}')
    harmony = _harmony(project['harmony_v2'], bars, clock.total_ticks)
    def timed(item, label):
        a, b = max(0, item['start_tick']), min(clock.total_ticks, item['end_tick'])
        return dict(start_tick=a, end_tick=b, start_sec=audio_seconds(clock, a),
                    end_sec=audio_seconds(clock, b), label=label)
    sections = [timed(e, e['label']) for e in project['shared_analysis']['sections']
                if e['end_tick'] > 0 and e['start_tick'] < clock.total_ticks]
    shapes = {e['chord_id']: e['shape_name'] for m in project['harmony_v2']['measures']
              for e in m['events'] if e.get('shape_name')}
    shapes.update({d['chord_id']:d['shape_name'] for d in
                   project['arrangements']['guitar'].get('fingering_diagrams',[])
                   if d.get('chord_id') and d.get('shape_name')})
    chords = [dict(timed(e, e['sounding_name']), guitar_label=shapes.get(e['chord_id'],e['sounding_name']))
              for m in harmony['measures'] for e in m['events']]
    return clock, dict(audio_origin_seconds=clock.audio_origin_seconds,
                       first_tick_seconds=clock.seconds(0), first_tick_audio_seconds=audio_seconds(clock,0),
                       score_end_seconds=audio_seconds(clock, clock.total_ticks),
                       duration_seconds=s.frames/s.samplerate, sample_rate=s.samplerate, channels=s.channels,
                       total_frames=s.frames, full_recording=full_recording, midi=midi,
                       chords=chords, sections=sections)
