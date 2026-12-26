"""Piano performance, SMF readback, stereo sample rendering and delivery checks."""
from __future__ import annotations

from collections import defaultdict
import ctypes as ct
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import subprocess

import mido
import numpy as np
from scipy import signal
from scipy.ndimage import maximum_filter1d

from accompaniment_analysis import SongClock
from accompaniment_policy import KEY, uses_transcribed_strum
from piano_v2_source import check_midi
from score_export import PPQ

RATE = 44100
MARKERS = {'intro': 'Intro', 'outro': 'Outro', 'interlude': 'Interlude',
           'verse': 'Verse', 'pre_chorus': 'Pre-chorus', 'chorus': 'Chorus',
           'final_chorus': 'Final chorus', 'instrumental': 'Instrumental'}


def frame(clock, tick):
    return round((clock.seconds(tick) - clock.audio_origin_seconds) * RATE)


def sections(arr):
    prev = None
    for b in arr.form_plan['bar_assignments']:
        label = b['section'] if b['section'] in ('intro', 'outro', 'interlude') else b['form']
        if prev == 'outro' and label == 'intro' and b.get('texture') == 'silence':
            # A silent partial bar beyond the last instrumental window ends the outro.
            continue
        if label != prev:
            yield b['start_tick'], label
            prev = label


def clock_events(source, arr):
    clock = source.clock
    points = sorted({0, clock.total_ticks} |
                    {round((q - clock.origin) * PPQ) for q in clock.mapping.quarters
                     if 0 < (q - clock.origin) * PPQ < clock.total_ticks})
    last = None
    for a, b in zip(points, points[1:]):
        tempo = round(1e6 * (clock.seconds(b) - clock.seconds(a)) * PPQ / (b - a))
        if tempo != last:
            yield a, 'set_tempo', {'tempo': tempo}
            last = tempo
    notation = source.accepted_vocal_project['notation']
    keys = {0: notation['key']}
    keys.update((k['start_tick'], k['key']) for k in notation.get('key_segments', []))
    for tick, key in sorted(keys.items()):
        name = key['tonic'] + ('m' if key['mode'] == 'minor' else '')
        yield tick, 'key_signature', {'key': name}
    for tick, label in sections(arr):
        yield tick, 'marker', {'text': MARKERS.get(label, label)}


def performance(source, arr):
    """Preserve the anchor, accents and all releases. Offset only secondary chord attacks."""
    if uses_transcribed_strum(getattr(source,'binding',{}).get(KEY)):
        from piano_v2_stage import verify_strum_snapshot
        report = source.instrumental_arrangement_v2
        verify_strum_snapshot(source.binding,report if 'effective_gate' in report else vars(source),
                              report['strum_groups'],arr.notes)
    groups = defaultdict(list)
    for n in arr.notes:
        groups[n['on_tick'], n['hand']].append(n)
    clock = source.clock
    for (tick, hand), chord in sorted(groups.items()):
        order = sorted(chord, key=lambda n: (not n.get('melody_accent'), n['pitch_midi']))
        for i, n in enumerate(order):
            delay = 0 if n.get('melody_accent') or n['voice_role'] in ('melody', 'bass') else min(.011, .003*i)
            on = max(tick, math.floor(clock.tick(clock.seconds(tick) + delay) + 1e-8))
            on = min(on, n['key_up_tick'] - 1)
            if 'timeline_v38' in source.gate:
                from accompaniment_plan_v38 import piano_allowed
                if not piano_allowed(source.gate,dict(n,on_tick=on)):
                    on = tick
                if not piano_allowed(source.gate,dict(n,on_tick=on)):
                    raise ValueError('钢琴实响起音不在共享门控允许的区间内')
            if (on < tick or not 38 <= n['velocity'] <= 100
                    or any(r['start_tick'] <= on < r['end_tick'] for k in ('rest_intervals', 'ringout_intervals')
                           for r in source.gate.get(k, []))):
                raise ValueError(f'钢琴落键超出门控或力度范围 {n["id"]}')
            yield on, n['key_up_tick'], n['pitch_midi'], int(hand == 'left'), n['velocity'], tick


def pedals(arr):
    events = [(e['tick'], e['value']) for e in arr.pedal]
    if not events or events[-1] != (arr.score_end_tick, 0):
        events.append((arr.score_end_tick, 0))
    return events


def write_midi(path, source, arr):
    from export_timing_revision import write_meter_events
    midi = mido.MidiFile(type=1, ticks_per_beat=PPQ)
    rows = [[], [], []]
    for t, typ, data in clock_events(source, arr):
        rows[0].append((t, 0, mido.MetaMessage(typ, **data)))
    for ch in range(2):
        rows[ch+1].append((0, -1, mido.Message('program_change', program=0, channel=ch)))
        for t, val in pedals(arr):
            rows[2].append((t, -1, mido.Message('control_change', control=64, value=val, channel=ch)))
    for on, up, pitch, ch, v, _ in performance(source, arr):
        rows[ch+1].append((on, 2, mido.Message('note_on', note=pitch, velocity=v, channel=ch)))
        rows[ch+1].append((up, 0, mido.Message('note_off', note=pitch, velocity=0, channel=ch)))
    for title, events in zip(('Conductor', 'Piano RH', 'Piano LH + Pedal'), rows):
        track = midi.add_track(title)
        prev = 0
        for t, _, msg in sorted(events, key=lambda x: x[:2]):
            track.append(msg.copy(time=t-prev))
            prev = t
        track.append(mido.MetaMessage('end_of_track', time=arr.score_end_tick-prev))
    midi.save(str(path))
    write_meter_events(path, source.actual_measure_timeline)
    return audit_midi(path, source, arr)


def audit_midi(path, source, arr):
    midi = mido.MidiFile(str(path))
    result = check_midi(Path(path).read_bytes(), source.clock, source.actual_measure_timeline)
    active, notes, cc, meta, programs = {}, [], [[], []], [], []
    if len(midi.tracks) != 3:
        raise ValueError('钢琴 MIDI 轨数不符')
    for i, track in enumerate(midi.tracks):
        t = 0
        for m in track:
            t += m.time
            if m.type in ('note_on', 'note_off'):
                key = m.channel, m.note
                if i != m.channel + 1 or not i:
                    raise ValueError('左右手通道不符')
                if m.type == 'note_on' and m.velocity:
                    if key in active:
                        raise ValueError('同键重复按下')
                    active[key] = (t, m.velocity)
                else:
                    if key not in active:
                        raise ValueError('没有按下的琴键被释放')
                    start, v = active.pop(key)
                    notes.append((start, t, m.note, m.channel, v))
            elif m.type == 'control_change':
                if i != 2 or m.control != 64 or m.channel > 1:
                    raise ValueError('踏板轨或通道不符')
                cc[m.channel].append((t, m.value))
            elif m.type == 'program_change':
                programs.append((i, m.channel, t, m.program))
            elif m.type in ('key_signature', 'set_tempo', 'marker'):
                meta.append((i, t, m.type, {k: v for k, v in m.dict().items() if k not in ('type', 'time')}))
            elif m.type not in ('time_signature', 'track_name', 'end_of_track'):
                raise ValueError(m)
    wanted = list(performance(source, arr))
    # Separately compare the decoded performance to the physical arrangement.
    # Each key-up uniquely identifies its attack for a given hand and pitch.
    keys = {(up, pitch, ch): (on, v) for on, up, pitch, ch, v in notes}
    if len(keys) != len(arr.notes):
        raise ValueError('实际按键次数不符')
    for n in arr.notes:
        addr = n['key_up_tick'], n['pitch_midi'], int(n['hand']=='left')
        on, vel = keys.pop(addr, (-1, -1))
        if (vel != n['velocity'] or not n['on_tick'] <= on < n['key_up_tick']
                or (n.get('melody_accent') and on != n['on_tick'])
                or source.clock.seconds(on)-source.clock.seconds(n['on_tick']) > .012):
            raise ValueError(('实按时长、重音或力度变化',n['id']))
    if (active or sorted(n[:5] for n in wanted) != sorted(notes)
            or programs != [(1, 0, 0, 0), (2, 1, 0, 0)]):
        raise ValueError('钢琴 MIDI 音符、通道、力度、音色或曲终松键不符')
    if cc[0] != cc[1] or cc[0] != pedals(arr) or cc[0][-1] != (arr.score_end_tick, 0):
        raise ValueError('两通道踏板事件不符')
    if sorted(meta) != sorted((0, *row) for row in clock_events(source, arr)):
        raise ValueError('速度、调号或段落事件不符')
    worst = max((source.clock.seconds(n[0])-source.clock.seconds(n[-1]) for n in wanted), default=0)
    if worst > .012:
        raise ValueError('落键差超过 12 ms')
    return dict(result, notes=len(notes), cc_per_channel=len(cc[0]), differences=0,
                max_delay_ms=worst*1000, end=arr.score_end_tick)


class FluidPiano:
    """Use the two interleaved outputs of the float API. No audio device or global settings."""
    def __init__(self, library, sf2):
        lib = ct.CDLL(str(library))
        ptr, integer = ct.c_void_p, ct.c_int

        def bind(name, typ, *args):
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = typ, args
            return fn

        settings = bind('new_fluid_settings', ptr)()
        self.close_settings = bind('delete_fluid_settings', None, ptr)
        self.settings = settings
        for key, num in [('synth.sample-rate', RATE), ('synth.gain', .42)]:
            self.check(bind('fluid_settings_setnum', integer, ptr, ct.c_char_p, ct.c_double)(
                settings, key.encode(), num))
        for key, val in [('synth.chorus.active', 0), ('synth.reverb.active', 0), ('synth.polyphony', 256)]:
            self.check(bind('fluid_settings_setint', integer, ptr, ct.c_char_p, integer)(
                settings, key.encode(), val))
        self.synth = bind('new_fluid_synth', ptr, ptr)(settings)
        self.close_synth = bind('delete_fluid_synth', None, ptr)
        self.synth_block = bind('fluid_synth_get_internal_bufsize', integer, ptr)(self.synth)
        self.write = bind('fluid_synth_write_float', integer, ptr, integer, ptr, integer, integer,
                          ptr, integer, integer)
        self.cmd = {name: bind('fluid_synth_'+name, integer, ptr, *([integer]*size))
                    for name, size in [('noteon', 3), ('noteoff', 2), ('cc', 3), ('all_sounds_off', 1)]}
        sf = bind('fluid_synth_sfload', integer, ptr, ct.c_char_p, integer)(self.synth, str(sf2).encode(), 1)
        self.check(sf)
        for ch in range(2):
            self.check(bind('fluid_synth_program_select', integer, ptr, integer, integer, integer, integer)(
                self.synth, ch, sf, 0, 0))
            self.send('cc', ch, 10, 69 if not ch else 57)

    @staticmethod
    def check(code):
        if code < 0:
            raise RuntimeError('FluidSynth 调用失败')

    def send(self, cmd, *args):
        self.check(self.cmd[cmd](self.synth, *args))

    def fill(self, buf):
        if len(buf):
            self.check(self.write(self.synth, len(buf), buf.ctypes.data, 0, 2, buf.ctypes.data, 1, 2))

    def close(self):
        self.close_synth(self.synth)
        self.close_settings(self.settings)


def rest_frames(source, clock, frames, attacks=(), adjustments=None):
    """Respect the performed end tick when analysis rounded across a real downbeat."""
    result = []
    for r in source.gate.get('rest_intervals', []):
        start = max(0, round((r['start_seconds']-clock.audio_origin_seconds)*RATE))
        end = min(frames, round((r['end_seconds']-clock.audio_origin_seconds)*RATE))
        beat = frame(clock, r['end_tick'])
        if start <= beat < end and beat in attacks:
            if adjustments is not None:
                adjustments.append(dict(tick=r['end_tick'], recorded_end=end, performed_end=beat))
            end = beat
        result.append((start, end))
    return result


def silence(samples, rests):
    """Fade the previous release only. The first sample after a rest is immutable."""
    previous = 0
    for a, b in sorted(rests):
        if not 0 <= a <= b <= len(samples):
            raise ValueError('静音区间越界')
        n = min(max(a - previous, 0), 540)
        if n:
            samples[a-n:a] *= np.linspace(1., 0., n)[:, None]
        samples[a:b] = 0
        previous = max(previous, b)


def peak(x):
    return float(np.max(np.abs(x), initial=0.))


def inspect_quiet(decoded, windows, pcm=None):
    result = []
    for a, b in windows:
        if not 0 <= a <= b <= len(decoded):
            raise ValueError('静音区间越界')
        left, right = min(a+576, b), max(a, b-1152)
        row = dict(start=a, end=b, guard_right=0, interior_frames=max(0, right-left),
                   interior_peak=peak(decoded[left:right]), release_peak=peak(decoded[a:left]),
                   pre_echo_peak=peak(decoded[right:b]))
        if pcm is not None:
            row['pcm_peak'] = peak(pcm[a:b])
        if row.get('pcm_peak', 0) or row['interior_peak'] > 1e-4:
            raise ValueError(('休止验收失败', row))
        result.append(row)
    return result


def audit_attacks(pcm, decoded, windows, attacks):
    # Compare the actual hammer transient, including simultaneous and staggered
    # strikes. Test both channels around zero lag, not a threshold crossing in MP3.
    edges = {b for _, b in windows}
    starts = sorted(set(attacks))
    rows = []
    targets = {starts[0]:starts[0]} if starts else {}
    for b in sorted(edges):
        after = [x for x in starts if x >= b]
        for x in after:
            if x != after[0] and x-b > 1152:
                break
            targets[x] = b
    for t,b in sorted(targets.items()):
        end = min(len(pcm)-32, t+1152)
        if end-t < 64:
            raise ValueError('落键位于文件尾端')
        ref = pcm[t:end].astype('d')
        out = decoded[t:end]
        # Normalized correlation rejects a shifted transient even on a rising envelope.
        around = np.pad(decoded[max(0,t-32):end+32], ((max(0,32-t),0),(0,0)))
        scores = []
        for lag in range(65):
            x = around[lag:lag+len(ref)].astype('d')
            scores.append(float(np.sum(x*ref) / max(1e-20, np.linalg.norm(x)*np.linalg.norm(ref))))
        row = dict(rest_end=b, frame=t, lag=int(np.argmax(scores))-32, corr=scores[32],
                   keys=attacks.count(t),
                   pcm_first64=peak(ref[:64]), decoded_first64=peak(out[:64]),
                   first_sample=peak(out[0]), first_ms=peak(out[:44]))
        if (not row['pcm_first64'] or not row['decoded_first64'] or row['corr'] < .95
                or row['lag'] != 0 or not row['first_sample']):
            raise ValueError(('边界起音不一致', row))
        rows.append(row)
    return rows


def encode_quiet(path, buf, rests, first_beat, attacks=()):
    windows = sorted(list(rests) + ([(0, first_beat)] if first_beat > 0 else []))
    if buf.dtype != np.float32 or buf.ndim != 2 or buf.shape[1] != 2 or not np.isfinite(buf).all():
        raise ValueError('需要双声道 32 位浮点母带')
    if any(a <= t < b for a, b in windows for t in attacks):
        raise ValueError('休止中存在真实落键')
    # synthesize already fades before rests. Never apply a second envelope.
    work = buf.copy()
    for a, b in windows:
        work[a:b] = 0
    if any(np.any(work[a:b]) for a,b in windows):
        raise ValueError('母带包含非零休止')
    for t in attacks:
        if not np.array_equal(work[t:t+1152], buf[t:t+1152]):
            raise ValueError(('静音处理改动了音头', t))
    ffmpeg('-y', *RAW, '-i', '-', '-c:a', 'libmp3lame', '-compression_level', '0',
           '-b:a', '320k', path, data=work.tobytes())
    decoded = decode(path)
    encoder = 'ffmpeg/libmp3lame'
    if len(decoded) != len(work):
        # Some FFmpeg muxers cap discard_padding at 1152. Let libsndfile
        # write the gapless length from the same complete, unpadded input.
        import soundfile
        soundfile.write(path, work, RATE, format='MP3', bitrate_mode='CONSTANT', compression_level=0)
        encoder = 'libsndfile/LAME'
        decoded = decode(path)
    if len(decoded) != len(work):
        raise ValueError('MP3 解码帧数变化')
    rate = int(subprocess.check_output(['ffprobe','-v','error','-select_streams','a:0',
               '-show_entries','stream=bit_rate','-of','csv=p=0',str(path)]))
    if rate != 320000:
        raise ValueError(('码率', rate))
    return decoded, dict(windows=inspect_quiet(decoded, windows, work),
                         attacks=audit_attacks(work, decoded, windows, attacks),
                         rate=RATE, channels=2, bitrate=rate, encoder=encoder, pcm_sha256=sha256(work).hexdigest())


def synthesize(source, arr, clock, frames, library, sf2):
    out = np.zeros((frames, 2), dtype=np.float32)
    events = []
    notes = list(performance(source, arr))
    rests = rest_frames(source, clock, frames, {frame(clock,n[0]) for n in notes})
    for on, up, pitch, ch, v, _ in notes:
        start, release = frame(clock, on), frame(clock, up)
        # An analysed rest may begin a few frames before the rounded score
        # release. Send key-up before all_sounds_off, never twice for one key.
        release = min([release]+[a for a, _ in rests if start < a < release])
        events.append((start, 3, 'noteon', ch, pitch, v))
        events.append((release, 0, 'noteoff', ch, pitch))
    for t, val in pedals(arr):
        for ch in range(2):
            events.append((frame(clock, t), -1, 'cc', ch, 64, val))
    for a, b in rests:
        for ch in range(2):
            events.append((a, 2, 'all_sounds_off', ch))
    instrument = FluidPiano(library, sf2)
    pos = 0
    new_phrase = True
    generated = 0
    block = instrument.synth_block
    try:
        for stop, _, cmd, *args in sorted(events):
            if not 0 <= stop <= frames:
                raise ValueError('采样时钟越界')
            instrument.fill(out[pos:stop])
            generated += stop-pos
            if cmd == 'all_sounds_off':
                new_phrase = True
            elif cmd == 'noteon' and new_phrase:
                # Discard only the unused part of a silent synthesizer block. No
                # silent prefix is left in front of the newly triggered sample.
                discard = (-generated) % block
                instrument.fill(np.empty((discard, 2), dtype='f'))
                generated += discard
                new_phrase = False
            instrument.send(cmd, *args)
            pos = stop
        instrument.fill(out[pos:])
    finally:
        instrument.close()
    # Remove subsonic noise. Keep both stereo samples, blend a short, quiet early reflection.
    filt = signal.butter(2, 28, 'highpass', fs=RATE, output='sos')
    prev = 0
    for a, b in sorted(rests)+[(frames, frames)]:
        part = out[prev:a]
        if len(part):
            part[:] = signal.sosfilt(filt, part, axis=0)
            part[911:] += .047 * part[:-911, ::-1]
        prev = max(prev, b)
    out[-2205:] *= np.linspace(1., 0., 2205)[:, None]
    silence(out, rests)
    if not np.isfinite(out).all() or not np.any(out[:, 0] != out[:, 1]):
        raise ValueError('采样无效或声道完全相同')
    return out


def ffmpeg(*opts, data=None):
    p = subprocess.run(['ffmpeg', '-nostdin', '-hide_banner', '-threads', '1', *map(str, opts)],
                       input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode:
        raise ValueError(p.stderr.decode(errors='replace')[-1500:])
    return p.stdout, p.stderr.decode(errors='replace')


RAW = ('-f', 'f32le', '-ar', RATE, '-ac', 2)


def loudness(buf):
    _, msg = ffmpeg(*RAW, '-i', '-', '-af', 'ebur128=peak=true:framelog=verbose',
                    '-f', 'null', '-', data=buf.tobytes())
    summary = msg.rsplit('Summary:', 1)[-1]
    return tuple(float(re.search(k+r':\s+([-+.\d]+)', summary)[1]) for k in ('I', 'Peak'))


def decode(path):
    import soundfile
    info = soundfile.info(path)
    if info.samplerate != RATE or info.channels != 2:
        raise ValueError(f'{path} 采样率或声道数不符')
    data = ffmpeg('-v', 'error', '-i', path, '-f', 'f32le', '-')[0]
    return np.frombuffer(data, '<f4').reshape(-1, 2)


def limit(buf, gain, vocal=None):
    # Look ahead 5 ms. A smoothed envelope covers peaks without scaling quiet passages down.
    x = buf * np.float32(10**(gain/20))
    load = np.max(np.abs(x), axis=1) / .75
    if vocal is not None:
        # Both players at unity. Reduce only local peaks that reinforce the vocal.
        for ch in range(2):
            room = .958 - np.sign(x[:, ch]) * vocal[:, ch]
            load = np.maximum(load, np.abs(x[:, ch]) / np.maximum(.001, room))
    env = 1 / maximum_filter1d(np.maximum(1., load), 1001)
    env = signal.lfilter(np.ones(221)/221, [1.], np.pad(env, (220, 0), mode='edge'))[220:]
    x *= env[:, None]
    return x


def measure(decoded, rests):
    if not np.isfinite(decoded).all():
        raise ValueError('解码出现非有限样本')
    level, tp = loudness(decoded)
    return dict(frames=len(decoded), peak=float(np.max(np.abs(decoded))), LUFS=level, dBTP=tp,
                side_rms=float(np.std(decoded[:, 0]-decoded[:, 1])*.5), rests=len(rests),
                rest_peak=max((float(np.max(np.abs(decoded[a:b]))) for a, b in rests if b>a), default=0.))


def render(folder, source, arr, release, env):
    from score_audio_delivery import audio_frames
    clock = SongClock(source.accepted_vocal_project)
    frames = audio_frames(clock, full_recording=source.binding.get('full_recording', False))
    attacks = sorted(frame(clock, n[0]) for n in performance(source, arr))
    adjustments = []
    rests = rest_frames(source, clock, frames, set(attacks), adjustments)
    actual, vocals = {}, None
    for role, ref in source.tracks.items():
        path = release / source.song / ref['name']
        if sha256(path.read_bytes()).hexdigest() != ref['sha256']:
            raise ValueError(f'正式文件摘要不符 {path}')
        track = decode(path)
        actual[role] = len(track)
        if role == 'vocals_audio':
            vocals = track
    if len(actual) != 4 or set(actual.values()) != {frames} or vocals is None:
        raise ValueError((frames, actual))
    sf = env / 'share/fluidr3/usr/share/sounds/sf2/FluidR3_GM.sf2'
    wave = synthesize(source, arr, clock, frames, env / 'lib/libfluidsynth.so', sf)
    level, _ = loudness(wave)
    gain = -19.0 - level
    path = folder / '钢琴弹唱谱.mp3'
    for attempt in range(4):
        buf = limit(wave, gain, vocals)
        dec, quiet = encode_quiet(path, buf, rests, frame(clock, 0), attacks)
        report = measure(dec, rests)
        mix = float(np.max(np.abs(dec+vocals)))
        report.update(origin=clock.audio_origin_seconds, first_beat=frame(clock, 0), **quiet,
                      rest_clock_adjustments=adjustments,
                      first_note_frame=attacks[0], first_nonzero_frame=int(np.argmax(np.any(dec!=0,axis=1))),
                      first_audible_frame_1e_3=int(np.argmax(np.max(np.abs(dec),axis=1)>.001)),
                      pre_roll_peak=float(np.max(np.abs(dec[:frame(clock, 0)]), initial=0)),
                      four_tracks=actual, mix_peak=mix, gain_db=gain, raw_lufs=level,
                      soundfont=sf.name, sf_sha256=sha256(sf.read_bytes()).hexdigest())
        if (len(dec) != frames or report['peak'] > .92 or report['dBTP'] > -1.5
                or report['side_rms'] < 1e-5 or report['sf_sha256'] !=
                '74594e8f4250680adf590507a306655a299935343583256f3b722c48a1bc1cb0'):
            raise ValueError(report)
        if -20 <= report['LUFS'] <= -18 and mix < 1:
            return report
        gain += (-19-report['LUFS']) if mix < 1 else -.4
    raise ValueError(report)


if __name__ == '__main__':
    import os
    import sys
    from piano_v2_stage import unpack
    for arg in sys.argv[1:]:
        src, arrangement = unpack(arg)
        out = Path('out') / Path(arg).name.split('.')[0]
        out.mkdir(exist_ok=True, parents=True)
        result = dict(song=src.song, midi=write_midi(out / '钢琴弹唱谱.mid', src, arrangement))
        result['audio'] = render(out, src, arrangement, Path(os.environ['ROOT']) / '主机回传/乐谱',
                                 Path(os.environ['AUDIO']))
        (out / 'audio.json').write_text(json.dumps(result, ensure_ascii=False, indent=2))
        print(result, flush=True)
