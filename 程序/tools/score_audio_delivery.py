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
from accompaniment_policy import uses_shared_plan, uses_transcribed_strum
from accompaniment_vocal_playback import align_samples
from export_timing_revision import write_meter_events
from guitar_pattern_performance import performance_notes
from guitar_performance_actions import action_velocity, instrumental_strum_velocity, project_legato
from guitar_song_form import source_digest
from guitar_variable_repeat import measure_timeline
from score_export import PPQ, sha256
from workspace_location import local_path


PLAYBACK_DYNAMICS_VERSION = '2'
MP3_ENCODING_VERSION = 'cbr-160k-v1'
MP3_CBR_BITRATE_KBPS = 160
MP3_CBR_COMPRESSION_LEVEL = 0.5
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
            if action['kind'] == 'strum':
                return action_velocity(action, role)
            i = {'p': 0, 'mp': 1, 'mf': 2, 'f': 3}.get(action.get('dynamic'), 2)
            if action['kind'] == 'pinch':
                return (69, 74, 79, 85)[i]
            return ((83, 88, 93, 99) if role == 'bass' else (76, 81, 86, 92))[i]
        if note.get('default_action_id'):
            return min(92, max(76, raw + 30))
        return 90 if role == 'bass' else 83
    if accent:
        return min(126, max(118, raw + 14))
    if action and action.get('kind') == 'strum':
        return instrumental_strum_velocity(action)
    if role == 'instrumental_melody':
        old = min(94, max(82, raw + 2))
        return round(92 + (old - 82) * 10 / 12)
    if role == 'bass':
        return min(88, max(80, raw + 6))
    return min(84, max(74, raw + 20))


def _verified_bass_policy(guitar):
    from accompaniment_policy import enabled, KEY
    summary = guitar.get('instrumental_arrangement_v2', {})
    if not enabled(summary):
        return None
    from instrumental_arrangement_v2 import _read_bound_evidence
    bound = guitar.get('instrumental_voice_replay', {}).get('instrumental_evidence')
    if not bound or not enabled(bound) or bound[KEY] != summary[KEY] or bound['digest'] != summary.get('evidence_digest'):
        raise ValueError('低音试听版本与证据不一致')
    gate, melody, _ = _read_bound_evidence(bound, bound['input_binding_digest'])
    return gate, melody['polyphonic_ir']


def performance_dynamics(guitar, notes, sections=()):
    """演奏路线已经展开逐弦时差。这里只按原音符编号取动作，不再移动起音。"""
    from guitar_performance_actions import action_index
    actions = action_index(guitar)
    policy = _verified_bass_policy(guitar)
    if policy and uses_shared_plan(guitar.get('default_right_hand_policy_version')):
        snapshot = guitar['instrumental_voice_replay']['instrumental_evidence']['accompaniment_v38']
        sections = snapshot['plan']['effective_sections']
    from accompaniment_policy import active, locked
    sweeps = {t['start_tick'] for t in guitar.get('attack_events', ()) if t.get('kind') == 'strum'}
    result = []
    for note in notes:
        tick = note['start_tick']
        section = next((s['kind'] for s in sections if s['start_tick'] <= tick < s['end_tick']),
                       note.get('section', 'instrumental' if note.get('role') == 'instrumental_melody' else 'vocal'))
        if not 0 <= tick < note['end_tick']:
            raise ValueError('吉他演奏音符的起止拍位无效')
        action = actions.get(note.get('id'))
        current = dict(note, section=section, action_kind=(action or {}).get('kind'),
                       velocity=_velocity(note, section, action))
        current.pop('natural_bass', None)
        if (uses_transcribed_strum(guitar.get('default_right_hand_policy_version'))
                and (action or {}).get('realization_kind')=='transcribed_strum'):
            current['transcribed_strum'] = True
        if (policy and section in INSTRUMENTAL and note.get('role') == 'bass'
                and note.get('source') == 'instrumental_arrangement_v2' and not note.get('melody_accent')
                and not locked(guitar, note) and tick not in sweeps and (action or {}).get('kind') != 'strum'):
            gate, ir = policy
            if any(active(ir, guitar.get('pure_strum_sections', ()), gate, s['section_id'], tick)
                   for s in ir['sections']):
                current.update(velocity=min(92, max(86, note.get('velocity', 78) + 12)), natural_bass=True)
        result.append(current)
    result = project_legato(guitar, result)
    result.sort(key=lambda n: (n['start_tick'], n['string'], n['pitch_midi']))
    # A slide out of a 124 accent would reach 105. Only cap the upper
    # end, propagating a capped predecessor through any subsequent link.
    capped = {}
    for current in result:
        kind = current.get('legato_in')
        if not kind:
            continue
        previous = capped.get((current['string'], current['start_tick']))
        if previous is not None:
            current['velocity'] = max(1, round(previous * (.85 if kind == 'slide' else .82)))
        if current['section'] in INSTRUMENTAL and current['velocity'] > 102:
            current['velocity'] = 102
        elif previous is None:
            continue
        capped[current['string'], current['end_tick']] = current['velocity']
    return result


def expanded_notes(project, bars=None, *, print_plan=None):
    """Return the actual attacks, durations, strings and dynamics used by both outputs."""
    if bars is None:
        bars = (print_plan or {}).get('actual_measure_timeline') or measure_timeline(project)
    guitar = project['arrangements']['guitar']
    from accompaniment_policy import enabled, uses_v311_plan
    enhanced = enabled(guitar.get('instrumental_arrangement_v2', {}))
    if uses_v311_plan(guitar.get('default_right_hand_policy_version')):
        from guitar_performance_actions import validate_effective_bindings

        validate_effective_bindings(guitar)
    if enhanced and 'instrumental_voice_replay' not in guitar:
        # 新生成工程在最终绑定之前也可能先试听，只读验证本轮保存的完整证据。
        evidence = project['instrumental_arrangement_v2']['replay']['evidence']
        guitar = dict(guitar, instrumental_voice_replay=dict(instrumental_evidence=evidence))
    played = performance_notes(guitar)
    form = project.get('guitar_performance_edition') or {}
    use_form = form.get('version') == 1 and form.get('source') == source_digest(project)
    if use_form:
        notes = _performance_edition_notes(form, bars, guitar, played)
    elif print_plan and print_plan.get('blocks'):
        notes = _stationary_notes(print_plan, bars, guitar, played)
    else:
        notes = played
    if enhanced:
        # 同一印刷行在二遍可能缩短、换指或休止，以实际小节的逐弦记录为准。
        from accompaniment_policy import active, locked
        bound = guitar['instrumental_voice_replay']['instrumental_evidence']
        ir = bound['melody']['polyphonic_ir']
        sweeps = {e['start_tick'] for e in guitar.get('attack_events', ()) if e.get('kind') == 'strum'}

        def bed(n):
            return n.get('source') == 'instrumental_arrangement_v2' and n.get('role') == 'bass'
        notes = [n for n in notes if not bed(n)]
        stops = guitar['instrumental_arrangement_v2'].get('rest_intervals', ())
        jumps = []
        if print_plan and print_plan.get('blocks'):
            from guitar_repeat_variants import printed_measure_sources
            printed = printed_measure_sources(print_plan)
            jumps = [b['start_tick'] for i,b in enumerate(bars,1)
                     if i > 1 and printed.get(i, i) != printed.get(i-1, i-1)+1]
        for group in form.get('groups', ()) if use_form else ():
            jumps.extend(bars[i]['start_tick'] for i in group['starts'][1:])
        for n in played:
            if not bed(n):
                continue
            t = n['start_tick']
            if not locked(guitar, n) and t not in sweeps:
                if any(r['start_tick'] <= t < r['end_tick'] for r in stops):
                    continue
                if not any(active(ir, guitar.get('pure_strum_sections', ()), bound['gate'], s['section_id'], t)
                           for s in ir['sections']):
                    notes.append(n)
                    continue
                end = next(b['end_tick'] for b in bars if b['start_tick'] <= t < b['end_tick'])
                if n.get('verified_ringout'):
                    end = min([n['end_tick']] + [j for j in jumps if j > t])
                end = min([end, n['end_tick']] + [r['start_tick'] for r in stops if r['start_tick'] > t])
                n = dict(n, end_tick=end)
            notes.append(n)
    sections = project.get('shared_analysis', {}).get('sections', ())
    if enhanced and uses_shared_plan(guitar.get('default_right_hand_policy_version')):
        from accompaniment_plan_v38 import allowed
        timeline = bound['gate']['timeline_v38']
        for n in notes:
            if not locked(guitar,n) and not allowed(timeline,n['start_tick'],
                    n.get('role')=='instrumental_melody' or n.get('verified_lead')):
                raise ValueError('反复展开后的吉他起音越过共享演奏门控')
    return performance_dynamics(guitar, notes, sections)


def melody_preview(vocal):
    """简谱导出与右手试听使用同一组清理后的实际发声起止。"""
    if 'vocal_cleanup_v38' in vocal:
        from vocal_cleanup_v38 import verify_music, predecessor
        predecessor(vocal)
        verify_music(vocal)
    return dict(instrument='piano',pedal=[],notes=[
        dict(n,start_tick=n['playback_start_tick'],end_tick=n['playback_end_tick'],
             velocity=80,hand='right') for n in vocal['quantized_notes']])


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


def validate_delivery_midi(path, track, vocal, bars, *, historical=False):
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
    if historical:
        # The legacy file is pinned byte-for-byte by Stage4b. Recheck all performed
        # notes against today's replay without applying v2 velocities to a v1 file.
        observed = [event[:-1] for event in observed]
        expected = [event[:-1] for event in expected]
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
    if min(accents, default=118) < 118 or max(backing, default=102) > 102:
        raise ValueError('吉他 MIDI 中的器乐重音必须响于普通器乐音')
    return {'note_count': len(observed), 'total_ticks': vocal['statistics']['total_ticks'],
            'duration_seconds': midi.length}


def audio_frames(clock, *, full_recording=False):
    frames = math.ceil((clock.seconds(clock.total_ticks) - clock.audio_origin_seconds + TAIL_SECONDS) * SAMPLE_RATE)
    if full_recording:
        # A final empty, extrapolated bar may have been retired for printing.
        duration = clock.project['audio_analysis']['duration_seconds']
        frames = max(frames, round((duration - clock.audio_origin_seconds) * SAMPLE_RATE))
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
    following = {}
    if any(n.get('transcribed_strum') for n in notes):
        next_on = {}
        for n in sorted(notes,key=lambda r:r['start_tick'],reverse=True):
            s = n['string']
            if n.get('transcribed_strum'):
                # 同弦若在逻辑收音点再次触弦，尾音最多保留到逐弦展开后的实际起音。
                nxt = next_on.get(s)
                finish = n['end_tick']
                if nxt is not None and nxt<=finish+20:
                    finish = nxt
                stop = clock.seconds(finish)
                following[id(n)] = min([stop]+[r['start_seconds'] for r in rest_intervals
                                               if r['start_seconds']>clock.seconds(n['start_tick'])])
            next_on[s] = n['start_tick']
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
        if id(note) in following:
            release_at = min(release_at,round((following[id(note)]-origin)*sample_rate))
        if note.get('natural_bass'):
            # 琴弦止音点已经过网格裁剪，淡出也应落在止音点之前。
            stop = min([note['end_tick']] + [n['start_tick'] for n in notes
                       if n['string'] == note['string'] and n['start_tick'] > note['start_tick']])
            sec = min([clock.seconds(stop)] + [r['start_seconds'] for r in rest_intervals
                      if r['start_seconds'] > clock.seconds(note['start_tick'])])
            release_at = round((sec - origin) * sample_rate)
        b = min(frames, release_at)
        if b <= a:
            continue
        t = np.arange(a - start, b - start, dtype=np.float32) / sample_rate
        freq = 440.0 * 2.0 ** ((note['pitch_midi'] - 69) / 12.0)
        soft = note.get('legato_in') in ('hammer_on','pull_off')
        exponent = 1.05
        if soft:
            harmonics = (1.0, .29, .105, .036)
            decay, harmonic_decay, attack_seconds = 2.25, .4, .022
        elif note.get('melody_accent'):
            exponent = 1.25
            harmonics = (1.0, .58, .36, .22, .13, .07, .04)
            decay, harmonic_decay, attack_seconds = 2.0, .23, .004
        elif note.get('role') == 'instrumental_melody':
            harmonics = (1.0, .48, .28, .15, .08)
            decay, harmonic_decay, attack_seconds = 2.5, .29, .006
        elif note.get('action_kind') == 'strum':
            exponent = 1.25
            harmonics = (1.0, .40, .20, .09, .04)
            decay, harmonic_decay, attack_seconds = 3.0, .34, .009
        else:
            exponent = 1.12 if note.get('action_kind') == 'pinch' else 1.0
            harmonics = (1.0, .44, .24, .11, .05)
            decay, harmonic_decay, attack_seconds = 2.55, .30, .007
            if note.get('natural_bass'):
                decay, harmonic_decay = 1.8, .26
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
        if id(note) in following:
            release = np.clip((release_at-1-start-t*sample_rate)/(.009*sample_rate),0.,1.)
        if linked:
            release = release*release*(3-2*release)
        output[a:b] += tone * attack * release * (note['velocity'] / 127.0) ** exponent * .11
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


def integrated_lufs(samples, rate=SAMPLE_RATE):
    """BS.1770-4 mono/stereo. Use the two libebur128 biquads at the actual sample rate."""
    from scipy.signal import sosfilt
    x = np.asarray(samples)
    if x.ndim == 1:
        x = x[:, None]
    if x.ndim != 2 or x.shape[1] not in (1, 2) or not np.isfinite(x).all():
        raise ValueError('响度测量需要有效的单声道或立体声')
    hop = round(rate / 10)
    n = len(x) // hop
    if n < 4:
        return -math.inf

    def stage(freq, q, shelf=False):
        k = math.tan(math.pi * freq / rate)
        d = 1 + k/q + k*k
        b = [1., -2., 1.]
        if shelf:
            h = 10**(3.999843853973347/20)
            m = h**.4996667741545416
            b = [(h+m*k/q+k*k)/d, 2*(k*k-h)/d, (h-m*k/q+k*k)/d]
        return b + [1., 2*(k*k-1)/d, (1-k/q+k*k)/d]

    sos = [stage(1681.974450955533, .7071752369554196, True),
           stage(38.13547087602444, .5003270373238773)]
    energy = np.zeros(n)
    for channel in x.T:
        filtered = sosfilt(sos, channel[:n*hop]).reshape(n, hop)
        energy += np.einsum('ij,ij->i', filtered, filtered) / hop
    blocks = np.convolve(energy, [.25]*4, mode='valid')
    audible = blocks[blocks >= 10**((-70 + .691)/10)]
    if not len(audible):
        return -math.inf
    return -.691 + 10*math.log10(audible[audible >= audible.mean()*.1].mean())


def rest_ranges(clock, intervals, frames):
    for r in intervals:
        a, b = (round((r[k] - clock.audio_origin_seconds) * SAMPLE_RATE)
                for k in ('start_seconds', 'end_seconds'))
        if min(frames, b) > max(0, a):
            yield max(0, a), min(frames, b)


def master_guitar_samples(samples, clock, rest_intervals, *, vocals=None, target_lufs=-18.):
    from piano_v2_audio import limit
    if samples.ndim != 2 or samples.shape[1] != CHANNELS or not len(samples):
        raise ValueError('吉他母带需要双声道')
    if vocals is not None and (vocals.shape != samples.shape or not np.isfinite(vocals).all()):
        raise ValueError('人声必须是与吉他等长的有效立体声')
    level = integrated_lufs(samples)
    gain = np.clip(target_lufs - level, -18., 12.) if math.isfinite(level) else 0.
    out = limit(samples, gain, vocals)
    # Float32 envelope multiplication can overshoot the ceiling by one ULP.
    np.clip(out, -.75, .75, out=out)
    ranges = list(rest_ranges(clock, rest_intervals, len(out)))
    for a, b in ranges:
        length = min(a, round(.005*SAMPLE_RATE))
        if length:
            out[a-length:a] *= np.linspace(1., 0., length)[:, None]
        out[a:b] = 0.
    if any(np.any(out[a:b]) for a, b in ranges):
        raise ValueError('母带编码前休止区未清零')
    return out


class PeakError(ValueError):
    pass


def validate_mp3_cbr_stream(path, expected_bitrate_kbps=MP3_CBR_BITRATE_KBPS):
    data = Path(path).read_bytes()
    pos, end = 0, len(data)
    if data.startswith(b'ID3'):
        if len(data) < 10 or data[3] not in (2, 3, 4) or data[4] == 255 or (
                data[5] & {2:63, 3:31, 4:15}[data[3]]) or max(data[6:10]) >= 128:
            raise ValueError('ID3v2 头无效')
        size = 0
        for byte in data[6:10]:
            size = size * 128 + byte
        pos = 10 + size
        if data[5] & 16:
            if data[pos:pos+10] != b'3DI' + data[3:10]:
                raise ValueError('ID3v2 尾标损坏')
            pos += 10
    first = pos
    rates = (0,32,40,48,56,64,80,96,112,128,160,192,224,256,320,0)
    count = padded = 0
    while pos < end:
        if end-pos == 128 and data.startswith(b'TAG', pos):
            break
        header = data[pos:pos+4]
        if (len(header) != 4 or header[0] != 255 or header[1] & 254 != 250
                or header[2] & 12 or header[3] >> 6 == 3 or header[3] & 3 == 2):
            raise ValueError(f'MPEG-1 Layer III 双声道 44100 Hz 帧头无效 {pos}')
        bitrate = rates[header[2] >> 4]
        if not bitrate or bitrate != expected_bitrate_kbps:
            raise ValueError(f'MP3 码率异常 {pos} {bitrate}')
        padding = (header[2] >> 1) & 1
        length = 144000 * bitrate // SAMPLE_RATE + padding
        if pos + length > end:
            raise ValueError('MP3 尾帧截断')
        if not count and data[pos+36:pos+40] != b'Info':
            raise ValueError('首帧缺少 CBR Info 标记')
        pos += length
        count += 1
        padded += padding
    if count < 2:
        raise ValueError('缺少音频帧')
    # Info counts exclude the information frame, byte totals include it.
    flags = int.from_bytes(data[first+40:first+44], 'big')
    field = first + 44
    for flag, expected in ((1, count-1), (2, pos-first)):
        if flags & flag:
            if int.from_bytes(data[field:field+4], 'big') != expected:
                raise ValueError('Info 帧数或字节数不符')
            field += 4
    return dict(frames=count, padded=padded, bitrate_kbps=expected_bitrate_kbps)


def validate_mp3(path, frames, *, vocals=None, ceiling=.92, require_cbr=True):
    """Decode to EOF as well as checking the format and declared sample length."""
    if require_cbr:
        validate_mp3_cbr_stream(path)
    if vocals is not None and (vocals.shape != (frames, CHANNELS) or not np.isfinite(vocals).all()):
        raise ValueError('回读人声必须与吉他同帧长双声道')
    with sf.SoundFile(path) as stream:
        if (stream.format != 'MP3' or stream.subtype != 'MPEG_LAYER_III' or
                (stream.samplerate, stream.channels, stream.frames) != (SAMPLE_RATE, CHANNELS, frames)):
            raise ValueError(f'MP3 回读的采样率、声道、格式或总帧数与统一时钟不符：{path}')
        decoded, peak = 0, 0.
        for samples in stream.blocks(blocksize=BLOCK_FRAMES, dtype='float32', always_2d=True):
            if not np.isfinite(samples).all():
                raise ValueError(f'MP3 回读出现无效样本：{path}')
            if vocals is not None and np.max(np.abs(samples + vocals[decoded:decoded+len(samples)])) >= 1.:
                raise PeakError('吉他和单人声解码叠播达到满幅')
            decoded += len(samples)
            peak = max(peak, float(np.abs(samples).max(initial=0)))
        if decoded != frames:
            raise ValueError(f'MP3 解码没有读到统一时钟的末帧：{path}')
        if ceiling is not None and peak > ceiling:
            raise PeakError(f'MP3 解码峰值过高 {peak}')
        return peak


def write_mp3(path, samples, *, vocals=None):
    if samples.ndim != 2 or samples.shape[1] != CHANNELS or not np.isfinite(samples).all():
        raise ValueError(f'MP3 编码需要有效的立体声样本：{path}')
    gain = min(1., .90/max(.90, float(np.abs(samples).max(initial=0))))
    for attempt in range(10):
        with sf.SoundFile(path, mode='w', samplerate=SAMPLE_RATE, channels=CHANNELS,
                          format='MP3', subtype='MPEG_LAYER_III', bitrate_mode='CONSTANT',
                          compression_level=MP3_CBR_COMPRESSION_LEVEL) as stream:
            for begin in range(0, len(samples), BLOCK_FRAMES):
                stream.write(samples[begin:begin + BLOCK_FRAMES]*gain)
        try:
            validate_mp3(path, len(samples), vocals=vocals, ceiling=.92)
            return
        except PeakError:
            if attempt == 9:
                raise
            gain *= .9


def deliver(project, output_dir, label, *, guitar_only=False, skip_originals=False, source_root=None, print_plan=None,
            full_recording=False, vocals_path=None, mastering_report=None):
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
    frames = audio_frames(clock, full_recording=full_recording)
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
        transpose = int(vocal['notation'].get('transpose_semitones', 0))
        for key, (source, offset) in sources.items():
            aligned = aligned_source(source, offset, clock.audio_origin_seconds, frames, 0 if key == 'mix' else transpose)
            if key=='vocals' and 'vocal_cleanup_v38' in vocal:
                from vocal_cleanup_v38 import audition
                aligned = audition(aligned,SAMPLE_RATE,clock.audio_origin_seconds,vocal)
            write_mp3(staged[key + '_audio'], aligned)
        samples = synthesize_guitar_samples(track['notes'], clock, frames, rests)
        path = staged.get('vocals_audio', vocals_path)
        vocals = None
        if path is not None:
            vocals, rate = sf.read(path, dtype='float32', always_2d=True)
            if rate != SAMPLE_RATE:
                raise ValueError('人声采样率与吉他不一致')
        samples = master_guitar_samples(samples, clock, rests, vocals=vocals)
        if mastering_report is not None:
            ranges = rest_ranges(clock, rests, frames)
            mastering_report.update(pcm_peak=float(np.abs(samples).max()),
                                    pcm_rest_peak=max((float(np.abs(samples[a:b]).max())
                                                       for a,b in ranges), default=None))
        write_mp3(staged['guitar_audio'], samples, vocals=vocals)
        for role, destination in result.items():
            staged[role].replace(destination)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--label', required=True)
    parser.add_argument('--source-root', type=Path)
    parser.add_argument('--vocals-path', type=Path)
    parser.add_argument('--full-recording', action='store_true')
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--guitar-only', action='store_true')
    selection.add_argument('--skip-originals', action='store_true')
    args = parser.parse_args()
    files = deliver(args.project, args.output, args.label, source_root=args.source_root, vocals_path=args.vocals_path,
                    guitar_only=args.guitar_only, skip_originals=args.skip_originals, full_recording=args.full_recording)
    print(json.dumps({role: str(path) for role, path in files.items()}, ensure_ascii=False))


if __name__ == '__main__':
    main()
