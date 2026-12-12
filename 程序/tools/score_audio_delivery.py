"""Export the sounds of the prepared guitar print and its synchronized source tracks."""
import argparse
from bisect import bisect_right
from collections import defaultdict
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory

import mido
import numpy as np
import soundfile as sf

from accompaniment_analysis import SongClock
from accompaniment_export import write_midi
from accompaniment_vocal_playback import align_samples
from export_timing_revision import write_meter_events
from guitar_pattern_performance import performance_notes
from guitar_performance_actions import action_velocity, instrumental_strum_velocity, project_legato
from guitar_song_form import source_digest
from guitar_variable_repeat import measure_timeline
from score_export import PPQ, sha256
from workspace_location import local_path


SAMPLE_RATE = 44100
CHANNELS = 2
BLOCK_FRAMES = 16384
TAIL_SECONDS = 0.5
INSTRUMENTAL = {'intro', 'interlude', 'outro', 'instrumental'}
FILE_SUFFIXES = {
    'guitar_midi': '_吉他弹唱谱.mid',
    'guitar_audio': '_吉他弹唱谱.mp3',
    'accompaniment_audio': '_原曲伴奏.mp3',
    'mix_audio': '_原唱.mp3',
    'vocals_audio': '_单人声.mp3',
}


def _performance_edition_notes(form, bars, guitar, played):
    if len(form['measures']) != len(bars):
        raise ValueError('演奏表没有覆盖实际小节')
    # Each measure is already at its chronological position. The repeat declarations
    # identify first-pass metadata even when the first pass shortened a ringing note.
    first_pass = {}
    for group in form.get('groups', ()):
        first, *later = group['starts']
        for target in later:
            for offset in range(group['length']):
                a, b = first + offset, target + offset
                if form['measures'][a]['notes'] == form['measures'][b]['notes']:
                    first_pass[b] = a
    first_pass.update({row['measure'] - 1: row['from_measure'] - 1 for row in form.get('changes', ())})
    if form.get('route'):
        visits = []
        for step in form['route']:
            block = form['blocks'][step['block']]
            start = block['starts'][step['visit']]
            visits.extend(range(start, start + block['length']))
        if visits != list(range(len(bars))):
            raise ValueError('演奏表中的反复路线没有按时间顺序覆盖全曲')

    from guitar_performance_actions import action_index
    by_note = action_index(guitar)
    sources = {}
    by_beat = defaultdict(list)
    for raw, actual in zip(guitar['notes'], played):
        key = (raw['start_tick'], raw['string'], raw['fret'], raw['pitch_midi'])
        if key in sources:
            raise ValueError('原演奏音符的拍位、弦品和音高重复')
        sources[key] = (raw, actual['start_tick'] - raw['start_tick'])
        by_beat[raw['start_tick']].append(raw)
    result = []
    for i, measure in enumerate(form['measures']):
        printed_from = first_pass.get(i, i)
        start = bars[i]['start_tick']
        first = bars[printed_from]['start_tick']
        for note in measure['notes']:
            sound = (note['string'], note['fret'], note['pitch'])
            own = sources.get((start + note['at'], *sound))
            match = sources.get((first + note['at'], *sound)) or own
            # A selected right-hand action belongs to this visit, even when its
            # display shares the first visit's printed row.
            if own and own[0]['id'] in by_note:
                match = own
            if match:
                raw, delay = match
                role = raw.get('role', 'harmony')
                accent = bool(raw.get('melody_accent'))
            else:
                # Early editions could revoice ordinary singing accompaniment.
                # Use the unique role of the source action when its string changed.
                roles = {n.get('role', 'harmony') for n in by_beat[first + note['at']]}
                if form.get('shared_original_picking') or not measure.get('editable'):
                    raise ValueError(f'第 {i + 1} 小节的实印音找不到原演奏音符')
                role = next(iter(roles)) if len(roles) == 1 else 'harmony'
                raw, delay, accent = {}, 0, False
            at = start + note['at']
            result.append({**raw, 'start_tick': at + delay, 'end_tick': at + note['length'],
                           'pitch_midi': note['pitch'], 'string': note['string'], 'fret': note['fret'],
                           'velocity': note['velocity'], 'role': role, 'melody_accent': accent})
    return result


def _stationary_notes(plan, bars, guitar, played):
    from guitar_repeat_variants import printed_measure_sources

    printed = printed_measure_sources(plan)
    if set(printed) != set(range(1, len(bars) + 1)):
        raise ValueError('实印反复路线没有覆盖实际小节')

    starts = [bar['start_tick'] for bar in bars]
    attacks = defaultdict(list)
    ties = defaultdict(set)
    for raw, actual in zip(guitar['notes'], played):
        i = bisect_right(starts, raw['start_tick'])
        if not i or raw['start_tick'] >= bars[i - 1]['end_tick']:
            raise ValueError('实印音符起音不在任何演奏小节')
        attacks[i].append(actual)
        for j in range(i + 1, bisect_right(starts, raw['end_tick'] - 1) + 1):
            ties[j].add((raw['string'], raw['fret']))

    result = []
    ringing = []
    prior = None
    for visit in range(1, len(bars) + 1):
        source = printed[visit]
        start = starts[visit - 1]
        ringing = [n for n in ringing if n['end_tick'] > start]
        if prior is not None and source != prior + 1:
            # A jump can only carry a note into a bar that shows its tie.
            for note in ringing:
                if (note['string'], note['fret']) not in ties[source]:
                    note['end_tick'] = start
        shift = start - starts[source - 1]
        for note in attacks[source]:
            played_note = {**note, 'start_tick': note['start_tick'] + shift, 'end_tick': note['end_tick'] + shift}
            result.append(played_note)
            ringing.append(played_note)
        prior = source
    return result


def _velocity(note, section, action=None):
    raw = int(note.get('velocity', 80))
    accent = note.get('melody_accent')
    role = note.get('role')
    if section not in INSTRUMENTAL:
        if accent:
            return min(112, max(106, raw))
        if action:
            return action_velocity(action, role)
        if note.get('default_action_id'):
            return min(84,max(1,raw))
        return 72 if role == 'bass' else 58
    if accent:
        return min(126, max(118, raw + 14))
    if action and action.get('kind') == 'strum':
        return instrumental_strum_velocity(action)
    if role == 'instrumental_melody':
        return min(94, max(82, raw + 2))
    if role == 'bass':
        return min(62, max(54, raw - 20))
    return min(50, max(40, raw - 14))


def performance_dynamics(guitar, notes, sections=()):
    """演奏路线已经展开逐弦时差。这里只按原音符编号取动作，不再移动起音。"""
    from guitar_performance_actions import action_index
    actions = action_index(guitar)
    result = []
    for note in notes:
        tick = note['start_tick']
        section = next((s['kind'] for s in sections if s['start_tick'] <= tick < s['end_tick']),
                       note.get('section', 'instrumental' if note.get('role') == 'instrumental_melody' else 'vocal'))
        if not 0 <= tick < note['end_tick']:
            raise ValueError('吉他演奏音符的起止拍位无效')
        velocity = _velocity(note, section, actions.get(note.get('id')))
        result.append({**note, 'section':section, 'velocity':velocity})
    result = project_legato(guitar, result)
    return sorted(result, key=lambda n: (n['start_tick'], n['string'], n['pitch_midi']))


def expanded_notes(project, bars=None, *, print_plan=None):
    """Return the actual attacks, durations, strings and dynamics used by both outputs."""
    if bars is None:
        bars = (print_plan or {}).get('actual_measure_timeline') or measure_timeline(project)
    guitar = project['arrangements']['guitar']
    played = performance_notes(guitar)
    form = project.get('guitar_performance_edition') or {}
    if form.get('version') == 1 and form.get('source') == source_digest(project):
        notes = _performance_edition_notes(form, bars, guitar, played)
    elif print_plan and print_plan.get('blocks'):
        notes = _stationary_notes(print_plan, bars, guitar, played)
    else:
        notes = played
    sections = project.get('shared_analysis', {}).get('sections', ())
    return performance_dynamics(guitar, notes, sections)


def delivery_parts(project, *, print_plan=None):
    """Use the actual print timeline and project seconds map for file validation."""
    bars = (print_plan or {}).get('actual_measure_timeline') or measure_timeline(project)
    notes = expanded_notes(project, bars, print_plan=print_plan)
    # The projection above has already applied all right-hand action offsets.
    # Only the actual notes and the instrument tag belong in the MIDI writer.
    track = {'instrument': 'guitar', 'notes': [
        {k: v for k, v in n.items() if k != 'selection_action_id'} for n in notes]}
    vocal = project['accepted_vocal_project']
    total_ticks = max(vocal['statistics']['total_ticks'], bars[-1]['end_tick'] if bars else 0,
                      max((n['end_tick'] for n in notes), default=0))
    clock = SongClock(vocal)
    points = sorted({0, total_ticks} | {tick for k in vocal['timing']['knots']
                                       if 0 < (tick := round((k['quarter'] - clock.origin) * PPQ)) < total_ticks})
    tempos = []
    for start, end in zip(points, points[1:]):
        tempo = round((clock.seconds(end) - clock.seconds(start)) * PPQ * 1_000_000 / (end - start))
        if not tempos or tempo != mido.bpm2tempo(tempos[-1]['bpm']):
            tempos.append({'tick': start, 'bpm': mido.tempo2bpm(tempo)})
    notation = vocal['notation']
    midi_vocal = {**vocal, 'statistics': {**vocal['statistics'], 'total_ticks': total_ticks},
                  'tempo_events': tempos, 'notation': {**notation, 'key_segments': [
                      s for s in notation.get('key_segments', []) if s.get('start_tick', 0) <= total_ticks]}}
    return track, midi_vocal, bars


def validate_delivery_midi(path, track, vocal, bars):
    """Read the Standard MIDI File and compare the exact onset, release and velocity of each string."""
    midi = mido.MidiFile(path)
    if midi.type != 1 or midi.ticks_per_beat != PPQ or len(midi.tracks) != 7:
        raise ValueError('吉他 MIDI 的格式、拍分辨率或弦轨道数量不符')
    active, observed, meters, tempos = {}, [], [], []
    for index, midi_track in enumerate(midi.tracks):
        tick = 0
        for msg in midi_track:
            tick += msg.time
            if msg.type in ('set_tempo', 'time_signature'):
                if index != 0:
                    raise ValueError('吉他 MIDI 的换速或拍号出现在弦轨道上')
                if msg.type == 'set_tempo':
                    tempos.append((tick, msg.tempo))
                else:
                    meters.append((tick, msg.numerator, msg.denominator))
            if msg.type not in ('note_on', 'note_off'):
                continue
            if msg.channel != index - 1:
                raise ValueError('吉他 MIDI 的音符通道与弦轨道不符')
            key = (msg.channel, msg.note)
            if msg.type == 'note_on' and msg.velocity:
                if key in active:
                    raise ValueError('吉他 MIDI 的同弦同音出现重叠起音')
                active[key] = (tick, msg.velocity)
            else:
                if key not in active:
                    raise ValueError('吉他 MIDI 存在没有起音的结束事件')
                start, velocity = active.pop(key)
                observed.append((start, tick, msg.note, msg.channel, velocity))
        if tick != vocal['statistics']['total_ticks']:
            raise ValueError('吉他 MIDI 的轨道结束拍位与工程不符')
    expected = sorted((n['start_tick'], n['end_tick'], n['pitch_midi'], 6 - n['string'], n['velocity'])
                      for n in track['notes'])
    if active or sorted(observed) != expected:
        raise ValueError('吉他 MIDI 的起止拍位、音高、弦通道或力度与实印演奏不符')
    expected_meters, prior = [], None
    for bar in bars:
        meter = tuple(bar['meter'])
        if meter != prior:
            expected_meters.append((bar['start_tick'], *meter))
            prior = meter
    expected_tempos = [(t['tick'], mido.bpm2tempo(t['bpm'])) for t in vocal['tempo_events']]
    if meters != expected_meters or tempos != expected_tempos:
        raise ValueError('吉他 MIDI 的拍号或速度曲线与实印演奏不符')
    backing = [n['velocity'] for n in track['notes']
               if n['section'] in INSTRUMENTAL and not n.get('melody_accent')]
    accents = [n['velocity'] for n in track['notes']
               if n['section'] in INSTRUMENTAL and n.get('melody_accent')]
    if accents and backing and min(accents) <= max(backing):
        raise ValueError('吉他 MIDI 中的器乐重音必须响于普通器乐音')
    return {'note_count': len(observed), 'total_ticks': vocal['statistics']['total_ticks'],
            'duration_seconds': midi.length}


def audio_frames(clock):
    frames = math.ceil((clock.seconds(clock.total_ticks) - clock.audio_origin_seconds + TAIL_SECONDS) * SAMPLE_RATE)
    if frames <= 0:
        raise ValueError('统一音频时钟的总帧数必须为正数')
    return frames


def _slide_phase(chain, clock, sample_rate, frames):
    """One oscillator per string, integrated from the first note even for a clipped preview."""
    times = np.arange(frames, dtype=np.float64) / sample_rate
    start = clock.seconds(chain[0]['start_tick'])
    pitch = np.full(frames, chain[0]['pitch_midi'], dtype=np.float64)
    for left,right in zip(chain,chain[1:]):
        at = clock.seconds(right['start_tick'])
        half = min(.045, .4*(at-clock.seconds(left['start_tick'])), .4*(clock.seconds(right['end_tick'])-at))
        u = np.clip((times-(at-start)+half)/(2*half), 0., 1.)
        pitch += (right['pitch_midi']-left['pitch_midi']) * (u*u*(3-2*u))
    increments = (2*np.pi*440/sample_rate) * np.exp2((pitch-69)/12.)
    phase = np.cumsum(increments)
    return phase-increments[0]


def guitar_buffer(notes, clock, frames, rest_intervals, sample_rate, origin):
    """网页选区、整曲和正式导出共用同一种拨弦音色、力度响应和休止区。"""
    output = np.zeros(frames, dtype=np.float32)
    slides = {(n['start_tick'], n['string']):n for n in notes if n.get('legato_in') == 'slide'}
    for note in notes:
        if note.get('legato_in') == 'slide':
            continue
        chain = [note]
        while chain[-1].get('legato_out') == 'slide':
            chain.append(slides[chain[-1]['end_tick'], note['string']])
        start = round((clock.seconds(note['start_tick']) - origin) * sample_rate)
        a = max(0, start)
        linked = chain[-1].get('legato_out') in ('hammer_on','pull_off')
        tail = .021 if linked else .08
        release_at = round((clock.seconds(chain[-1]['end_tick']) - origin + tail) * sample_rate)
        b = min(frames, release_at)
        if b <= a:
            continue
        t = np.arange(a - start, b - start, dtype=np.float32) / sample_rate
        freq = 440.0 * 2.0 ** ((note['pitch_midi'] - 69) / 12.0)
        soft = note.get('legato_in') in ('hammer_on','pull_off')
        if soft:
            harmonics = (1.0, .29, .105, .036)
            decay, harmonic_decay, attack_seconds = 2.25, .4, .022
        elif note.get('melody_accent'):
            harmonics = (1.0, .58, .36, .22, .13, .07, .04)
            decay, harmonic_decay, attack_seconds = 2.0, .23, .004
        elif note.get('role') == 'instrumental_melody':
            harmonics = (1.0, .48, .28, .15, .08)
            decay, harmonic_decay, attack_seconds = 2.5, .29, .006
        else:
            harmonics = (1.0, .40, .20, .09, .04)
            decay, harmonic_decay, attack_seconds = 3.0, .34, .009
        phase = None
        if len(chain) > 1:
            phase = _slide_phase(chain, clock, sample_rate, b-start)[a-start:]
            freq = 440. * 2**((max(n['pitch_midi'] for n in chain)-69)/12.)
            decay *= .73
        tone = np.zeros_like(t)
        for harmonic, weight in enumerate(harmonics, 1):
            if freq * harmonic >= sample_rate * .47:
                break
            angle = phase * harmonic if phase is not None else 2 * np.pi * freq * harmonic * t
            tone += weight * np.sin(angle) * np.exp(-t * (decay + harmonic_decay * harmonic))
        attack = np.minimum(1.0, t / attack_seconds)
        if soft:
            attack = attack*attack*(3-2*attack)
        release = np.minimum(1.0, ((release_at - start) / sample_rate - t) / (tail if linked else .06))
        if linked:
            release = release*release*(3-2*release)
        output[a:b] += tone * attack * release * (note['velocity'] / 127.0) ** 1.25 * .11
    ranges = [(max(0, round((r['start_seconds'] - origin) * sample_rate)),
               min(frames, round((r['end_seconds'] - origin) * sample_rate))) for r in rest_intervals]
    for a, b in ranges:
        if b > a:
            output[a:b] = 0.0
    if any(np.any(output[a:b] != 0.0) for a, b in ranges if b > a):
        raise ValueError('吉他试听轨编码前仍有未清零的休止段样本')
    return output


def synthesize_guitar_samples(notes, clock, frames, rest_intervals):
    output = guitar_buffer(notes, clock, frames, rest_intervals, SAMPLE_RATE, clock.audio_origin_seconds)
    peak = float(np.abs(output).max(initial=0))
    if peak:
        output *= .88 / peak
    return np.repeat(output[:, None], CHANNELS, axis=1)


def _source_path(value, source_root):
    path = Path(local_path(value))
    return source_root / path if source_root is not None and not path.is_absolute() else path


def _resolve_sources(project, source_root):
    sources = project.get('shared_analysis', {}).get('input_binding', {}).get('sources', {})
    found = {}
    for key in ('accompaniment', 'mix', 'vocals'):
        record = sources.get(key)
        if key == 'vocals' and key not in sources:
            record = {'path': found['accompaniment'][0].with_name('vocals.wav')}
        if not record or not record.get('path'):
            raise ValueError(f'正式导出缺少音源记录：{key}')
        path = _source_path(record['path'], source_root)
        if not path.is_file():
            raise ValueError(f'正式导出找不到音源文件：{key}，{path}')
        if record.get('sha256') and sha256(path) != record['sha256'].lower():
            raise ValueError(f'正式导出的音源摘要与工程不符：{key}，{path}')
        offset = float(record.get('offset_seconds', 0.0))
        if not math.isfinite(offset):
            raise ValueError(f'音源起点偏移量无效：{key}')
        found[key] = (path, offset)
    return found


def aligned_source(path, offset_seconds, origin, frames, semitones=0):
    samples, rate = sf.read(path, always_2d=True, dtype='float32')
    if semitones:
        from librosa.effects import pitch_shift
        samples = pitch_shift(samples.T, sr=rate, n_steps=semitones).T
    if samples.shape[1] == 1:
        samples = np.repeat(samples, CHANNELS, axis=1)
    if samples.shape[1] != CHANNELS:
        raise ValueError(f'音源必须是单声道或立体声：{path}')
    aligned, _ = align_samples(samples, rate, SAMPLE_RATE, offset_seconds - origin, frames)
    peak = float(np.abs(aligned).max(initial=0))
    if peak > .97:
        aligned *= .97 / peak
    return aligned


def validate_mp3(path, frames):
    """Decode to EOF as well as checking the format and declared sample length."""
    with sf.SoundFile(path) as stream:
        if (stream.format != 'MP3' or stream.subtype != 'MPEG_LAYER_III' or
                (stream.samplerate, stream.channels, stream.frames) != (SAMPLE_RATE, CHANNELS, frames)):
            raise ValueError(f'MP3 回读的采样率、声道、格式或总帧数与统一时钟不符：{path}')
        decoded, peak = 0, 0.
        for samples in stream.blocks(blocksize=BLOCK_FRAMES, dtype='float32', always_2d=True):
            if not np.isfinite(samples).all():
                raise ValueError(f'MP3 回读出现无效样本：{path}')
            decoded += len(samples)
            peak = max(peak, float(np.abs(samples).max(initial=0)))
        if decoded != frames:
            raise ValueError(f'MP3 解码没有读到统一时钟的末帧：{path}')
        return peak


def write_mp3(path, samples):
    if samples.ndim != 2 or samples.shape[1] != CHANNELS or not np.isfinite(samples).all():
        raise ValueError(f'MP3 编码需要有效的立体声样本：{path}')
    gain = min(1., .90/max(.90, float(np.abs(samples).max(initial=0))))
    for _ in range(3):
        with sf.SoundFile(path, mode='w', samplerate=SAMPLE_RATE, channels=CHANNELS,
                          format='MP3', subtype='MPEG_LAYER_III') as stream:
            for begin in range(0, len(samples), BLOCK_FRAMES):
                stream.write(samples[begin:begin + BLOCK_FRAMES]*gain)
        peak = validate_mp3(path, len(samples))
        if peak <= .92:
            return
        gain *= .88/peak
    raise ValueError(f'MP3 解码峰值过高 {peak}')


def deliver(project, output_dir, label, *, guitar_only=False, skip_originals=False, source_root=None, print_plan=None):
    """Build and validate the requested files before making them available to the publisher."""
    if isinstance(project, (str, Path)):
        path = Path(project)
        if source_root is None:
            source_root = path.parent
        plan_path = path.parent / 'guitar/repeat_plan.json'
        if print_plan is None and plan_path.is_file():
            print_plan = json.loads(plan_path.read_bytes())
        project = json.loads(path.read_bytes())
    if not label or label in ('.', '..') or any(c in label for c in '\\/<>:"|?*') or any(ord(c) < 32 for c in label):
        raise ValueError('乐谱交付文件名前缀无效')
    source_root = Path(source_root).resolve() if source_root is not None else None
    sources = {} if guitar_only or skip_originals else _resolve_sources(project, source_root)
    track, vocal, bars = delivery_parts(project, print_plan=print_plan)
    clock = SongClock(vocal)
    frames = audio_frames(clock)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    roles = ('guitar_midi', 'guitar_audio', *(key + '_audio' for key in sources))
    result = {role: output_dir / (label + FILE_SUFFIXES[role]) for role in roles}
    with TemporaryDirectory(prefix='.score-audio-', dir=output_dir) as directory:
        staged = {role: Path(directory) / destination.name for role, destination in result.items()}
        midi = staged['guitar_midi']
        write_midi(midi, track, vocal)
        write_meter_events(midi, bars)
        validate_delivery_midi(midi, track, vocal, bars)
        guitar = project['arrangements']['guitar']
        rests = guitar.get('instrumental_arrangement_v2', {}).get('rest_intervals', guitar.get('rest_intervals', ()))
        write_mp3(staged['guitar_audio'], synthesize_guitar_samples(track['notes'], clock, frames, rests))
        transpose = int(vocal['notation'].get('transpose_semitones', 0))
        for key, (source, offset) in sources.items():
            aligned = aligned_source(source, offset, clock.audio_origin_seconds, frames, 0 if key == 'mix' else transpose)
            write_mp3(staged[key + '_audio'], aligned)
        for role, destination in result.items():
            staged[role].replace(destination)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--label', required=True)
    parser.add_argument('--source-root', type=Path)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--guitar-only', action='store_true')
    selection.add_argument('--skip-originals', action='store_true')
    args = parser.parse_args()
    files = deliver(args.project, args.output, args.label, source_root=args.source_root,
                    guitar_only=args.guitar_only, skip_originals=args.skip_originals)
    print(json.dumps({role: str(path) for role, path in files.items()}, ensure_ascii=False))


if __name__ == '__main__':
    main()
