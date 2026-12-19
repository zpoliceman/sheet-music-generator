from copy import deepcopy
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import mido
import numpy as np
import soundfile as sf

from accompaniment_analysis import SongClock
from accompaniment_export import write_midi
from export_timing_revision import write_meter_events
from guitar_song_form import source_digest
import score_audio_delivery as audio


def note(identity, start, end, string, fret, pitch, role, accent=False, **fields):
    return dict(id=identity, start_tick=start, end_tick=end, string=string, fret=fret, pitch_midi=pitch,
                role=role, melody_accent=accent, velocity=86, **fields)


def project_with(notes):
    bars = [dict(number=i, start_tick=start, end_tick=end, meter=meter, pickup=False)
            for i, (start, end, meter) in enumerate([(0, 1920, [4, 4]), (1920, 3840, [4, 4]),
                                                     (3840, 5280, [3, 4])], 1)]
    return {
        'accepted_vocal_project': {
            'timing': {'meter': [4, 4], 'score_start_quarter': 0, 'measure_timeline': bars,
                       'knots': [{'quarter': 0, 'seconds': .1}, {'quarter': 4, 'seconds': 2.1},
                                 {'quarter': 8, 'seconds': 3.7}, {'quarter': 11, 'seconds': 5.2}]},
            'time_only_revision': {'audio_origin_seconds': .05},
            'statistics': {'total_ticks': 5280, 'bar_ticks': 1920, 'measure_count': 3},
            'notation': {'key': {'tonic': 'C', 'mode': 'major'}, 'transpose_semitones': 0},
        },
        'arrangements': {'guitar': {'instrument': 'guitar', 'notes': notes}},
        'shared_analysis': {'sections': [{'kind': 'intro', 'start_tick': 0, 'end_tick': 3840},
                                         {'kind': 'vocal', 'start_tick': 3840, 'end_tick': 5280}]},
    }


def set_performance_edition(project, measures):
    project['guitar_performance_edition'] = {
        'version': 1, 'source': source_digest(project), 'measures': measures,
        'groups': [{'starts': [0, 1], 'length': 1}], 'changes': [{'measure': 2, 'from_measure': 1}],
        'blocks': [{'starts': [0, 1], 'length': 1}, {'starts': [2], 'length': 1}],
        'route': [{'block': 0, 'visit': 0}, {'block': 0, 'visit': 1}, {'block': 1, 'visit': 0}],
        'shared_original_picking': 2,
    }


class ScoreAudioDeliveryTests(unittest.TestCase):
    def test_performance_metadata_comes_from_first_printed_visit(self):
        row = [
            note('melody', 240, 1020, 1, 0, 64, 'instrumental_melody', True),
            note('unison', 240, 960, 2, 5, 64, 'harmony'),
            note('bass', 240, 960, 6, 0, 40, 'bass'),
            note('soft', 960, 1440, 3, 0, 55, 'instrumental_melody'),
            note('cut', 1800, 1980, 1, 1, 65, 'instrumental_melody', True),
        ]
        later_visit = [{**n, 'id': 'repeat_' + n['id'], 'start_tick': n['start_tick'] + 1920,
                        'end_tick': n['end_tick'] + 1920, 'role': 'harmony', 'melody_accent': False} for n in row]
        project = project_with(row + later_visit)
        notes = [dict(at=n['start_tick'], length=min(n['end_tick'], 1920) - n['start_tick'],
                      string=n['string'], fret=n['fret'], pitch=n['pitch_midi'], velocity=n['velocity']) for n in row]
        set_performance_edition(project, [dict(notes=notes), dict(notes=deepcopy(notes)), dict(notes=[])])
        unchanged = deepcopy(project)
        actual = audio.expanded_notes(project)
        self.assertEqual(project, unchanged)
        self.assertEqual(len(actual), 10)
        for shift in (0, 1920):
            group = {(n['start_tick'] - shift, n['string']): n for n in actual
                     if shift <= n['start_tick'] < shift + 1920}
            melody, second_string, bass, soft = [group[key] for key in ((240, 1), (240, 2), (240, 6), (960, 3))]
            self.assertEqual((melody['role'], second_string['role'], bass['role'], soft['role']),
                             ('instrumental_melody', 'harmony', 'bass', 'instrumental_melody'))
            self.assertTrue(melody['melody_accent'])
            self.assertFalse(second_string['melody_accent'])
            for n, band in zip((melody, second_string, bass, soft), ((118, 126), (74, 84), (80, 88), (92, 102))):
                self.assertTrue(band[0] <= n['velocity'] <= band[1])
            self.assertEqual(group[(1800, 1)]['end_tick'], shift + 1920)

    def test_stationary_print_jumps_use_canonical_attack_and_release_at_missing_tie(self):
        row = [note('copy', 1800, 2000, 1, 0, 64, 'instrumental_melody', True),
               note('old-second', 2160, 2640, 2, 5, 64, 'harmony'),
               note('ending', 4320, 4800, 1, 0, 64, 'harmony')]
        project = project_with(row)
        plan = {'blocks': [
            {'canonical_first': 1, 'length_bars': 1, 'occurrences': [{'first': 1}, {'first': 2}]},
            {'canonical_first': 3, 'length_bars': 1, 'occurrences': [{'first': 3}]},
        ]}
        actual = audio.expanded_notes(project, print_plan=plan)
        self.assertEqual([(n['start_tick'], n['end_tick'], n['string']) for n in actual],
                         [(1800, 1920, 1), (3720, 3840, 1), (4320, 4800, 1)])
        self.assertTrue(actual[1]['melody_accent'])
        plan['repeat_groups'] = [{'variant_bars': [{'canonical_measure': 1, 'source_measure': 2}]}]
        actual = audio.expanded_notes(project, print_plan=plan)
        self.assertEqual([(n['start_tick'], n['end_tick'], n['string']) for n in actual],
                         [(1800, 2000, 1), (2160, 2640, 2), (4320, 4800, 1)])

    def test_selected_strumming_projects_once_in_both_print_branches(self):
        for direction in ('down', 'up'):
            strings = [3, 2, 1] if direction == 'down' else [1, 2, 3]
            for use_form in (False, True):
                with self.subTest(direction=direction, performance_edition=use_form):
                    played = [note(f's{s}', 4080, 4320, s, 0, {1: 64, 2: 59, 3: 55}[s],
                                   'harmony', selection_action_id='action') for s in strings]
                    project = project_with(played)
                    project['arrangements']['guitar']['selected_pattern_actions'] = [
                        dict(id='action', start_tick=4080, strings=strings, note_ids=[n['id'] for n in played],
                             kind='strum', direction=direction, action_span_ticks=240)]
                    if use_form:
                        set_performance_edition(project, [{'notes': []}, {'notes': []}, {'notes': [
                            dict(at=240, length=240, string=n['string'], fret=0,
                                 pitch=n['pitch_midi'], velocity=n['velocity']) for n in played]}])
                    with patch.object(audio, 'performance_notes', wraps=audio.performance_notes) as project_notes:
                        track, vocal, bars = audio.delivery_parts(project)
                        project_notes.assert_called_once()
                    self.assertEqual([(n['start_tick'], n['string']) for n in track['notes']],
                                     list(zip([4080, 4084, 4088], strings)))
                    with TemporaryDirectory() as folder:
                        path = Path(folder) / 'sweep.mid'
                        write_midi(path, track, vocal)
                        write_meter_events(path, bars)
                        audio.validate_delivery_midi(path, track, vocal, bars)

    def test_read_back_midi_tempo_meter_duration_and_tampered_accent(self):
        project = project_with([note('accent', 240, 480, 1, 0, 64, 'instrumental_melody', True),
                                note('backing', 240, 480, 2, 5, 64, 'harmony'),
                                note('vocal-bass', 4200, 4440, 6, 0, 40, 'bass')])
        track, vocal, bars = audio.delivery_parts(project)
        with TemporaryDirectory() as folder:
            path = audio.deliver(project, folder, '合成样例', skip_originals=True)['guitar_midi']
            result = audio.validate_delivery_midi(path, track, vocal, bars)
            self.assertEqual(result['note_count'], 3)
            self.assertEqual(result['total_ticks'], 5280)
            self.assertAlmostEqual(result['duration_seconds'], 5.1, places=6)
            midi = mido.MidiFile(path)
            accent, = [msg for msg in midi.tracks[6] if msg.type == 'note_on']
            accent.velocity = 50
            midi.save(path)
            with self.assertRaisesRegex(ValueError, '力度'):
                audio.validate_delivery_midi(path, track, vocal, bars)
            accent.velocity = track['notes'][0]['velocity']
            meter = next(msg for msg in midi.tracks[0] if msg.type == 'time_signature')
            meter.numerator = 3
            midi.save(path)
            with self.assertRaisesRegex(ValueError, '拍号'):
                audio.validate_delivery_midi(path, track, vocal, bars)

    def test_guitar_rest_is_exact_zero_before_mp3_encoding(self):
        project = project_with([note('ring', 0, 960, 1, 0, 64, 'instrumental_melody', True)])
        guitar = project['arrangements']['guitar']
        guitar['instrumental_arrangement_v2'] = {'rest_intervals': [{'start_seconds': .25, 'end_seconds': .4}]}
        track, vocal, _ = audio.delivery_parts(project)
        clock = SongClock(vocal)
        frames = audio.audio_frames(clock)
        with TemporaryDirectory() as folder, patch.object(audio, 'write_mp3', wraps=audio.write_mp3) as encoder:
            result = audio.deliver(project, folder, '休止', guitar_only=True)
            samples = encoder.call_args.args[1]
            a, b = round(.2 * audio.SAMPLE_RATE), round(.35 * audio.SAMPLE_RATE)
            self.assertEqual(samples.shape, (frames, 2))
            self.assertEqual(np.max(np.abs(samples[a:b])), 0.0)
            self.assertGreater(np.max(np.abs(samples[:a])), .05)
            self.assertGreater(np.max(np.abs(samples[b:])), .05)
            audio.validate_mp3(result['guitar_audio'], frames)

    def test_four_tracks_share_frames_and_only_separated_sources_transpose(self):
        project = project_with([note('attack', 240, 1440, 1, 0, 64, 'instrumental_melody', True)])
        with TemporaryDirectory() as folder:
            root = Path(folder)
            sr = 22050
            seconds = np.arange(sr * 2) / sr
            mono = .3 * np.sin(2 * np.pi * 440 * seconds)
            stereo = np.stack([mono, .5 * mono], axis=1)
            sf.write(root / 'acc.wav', stereo, sr)
            sf.write(root / 'mix.wav', stereo, sr)
            sf.write(root / 'vocals.wav', mono, sr)
            project['shared_analysis']['input_binding'] = {'sources': {
                'accompaniment': {'path': 'acc.wav', 'offset_seconds': .25},
                'mix': {'path': 'mix.wav', 'offset_seconds': -.15},
            }}
            for shift in (2, -2):
                with self.subTest(semitones=shift):
                    project['accepted_vocal_project']['notation']['transpose_semitones'] = shift
                    paths = audio.deliver(project, root / f'output{shift}', '四轨', source_root=root)
                    self.assertEqual(set(paths), set(audio.FILE_SUFFIXES))
                    frames = math.ceil((5.2 - .05 + .5) * audio.SAMPLE_RATE)
                    for role in ('accompaniment_audio', 'mix_audio', 'vocals_audio', 'guitar_audio'):
                        audio.validate_mp3(paths[role], frames)
                        data, target_rate = sf.read(paths[role], always_2d=True)
                        if role == 'guitar_audio':
                            continue
                        rms = lambda array: np.sqrt(np.mean(array ** 2))
                        initial = rms(data[:int(.1 * target_rate), 0])
                        if role == 'accompaniment_audio':
                            self.assertLess(initial, .001)
                        else:
                            self.assertGreater(initial, .1)
                        window = data[target_rate // 2: 3 * target_rate // 2, 0]
                        peak_hz = np.argmax(np.abs(np.fft.rfft(window * np.hanning(len(window)))))
                        expected_hz = 440 if role == 'mix_audio' else 440 * 2 ** (shift / 12)
                        self.assertAlmostEqual(peak_hz, expected_hz, delta=1.0)
                        if role == 'vocals_audio':
                            np.testing.assert_allclose(data[:, 0], data[:, 1], atol=1e-5)
            project['shared_analysis']['input_binding']['sources']['vocals'] = {'path': 'missing.wav'}
            with self.assertRaisesRegex(ValueError, '找不到音源文件：vocals'):
                audio.deliver(project, root / 'bad', '缺轨', source_root=root)
            self.assertFalse((root / 'bad').exists())

    def test_source_offsets_place_and_crop_using_the_same_audio_origin(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / 'impulse.wav'
            signal = np.zeros((4000, 2), dtype=np.float32)
            signal[2000, :] = (.63, -.17)
            sf.write(source, signal, audio.SAMPLE_RATE, subtype='FLOAT')
            origin = 25 / audio.SAMPLE_RATE
            for source_offset in (100, -100):
                expected = 2000 + source_offset - 25
                got = audio.aligned_source(source, source_offset / audio.SAMPLE_RATE, origin, 4100)
                self.assertEqual(np.argmax(np.abs(got[:, 0])), expected)
                self.assertEqual(np.count_nonzero(got), 2)
                np.testing.assert_array_equal(got[expected], signal[2000])



class BassDeliveryTests(unittest.TestCase):
    def make(self, rest=False):
        from instrumental_arrangement_v2 import _voice_policy, _digest
        notes = [note('one', 0, 2040, 6, 0, 40, 'bass', source='instrumental_arrangement_v2'),
                 note('two', 1920, 2280, 6, 0, 40, 'bass', source='instrumental_arrangement_v2')]
        p = project_with(notes)
        g = p['arrangements']['guitar']
        sec = dict(section_id='s', start_tick=0, end_tick=3840, section_status='analyzed_active')
        stops = [dict(start_tick=1920, end_tick=3840)] if rest else []
        gate = dict(texture_onset_intervals=[sec], rest_intervals=stops)
        melody = dict(polyphonic_ir=dict(sections=[sec]))
        policy = _voice_policy(gate, version='3.2', accompaniment_policy_version='3.3')
        e = dict(input_binding_digest='x', gate=gate, melody=melody, digest=_digest(['x',gate,melody,policy]), **policy)
        g['instrumental_voice_replay'] = dict(instrumental_evidence=e)
        g['instrumental_arrangement_v2'] = dict(accompaniment_policy_version='3.3', evidence_digest=e['digest'],
                                               rest_intervals=stops)
        return p

    def test_both_repeat_routes_recheck_duration_and_rest(self):
        for rest in (True, False):
            p = self.make(rest)
            plan = {'blocks':[dict(canonical_first=1,length_bars=1,occurrences=[dict(first=1),dict(first=2)]),
                              dict(canonical_first=3,length_bars=1,occurrences=[dict(first=3)])]}
            expected = [1920] if rest else [1920,2280]
            for edition in (False, True):
                if edition:
                    row = dict(notes=[dict(at=0,length=1920,string=6,fret=0,pitch=40,velocity=78)])
                    set_performance_edition(p,[row,row,dict(notes=[])])
                out = audio.expanded_notes(p,print_plan=plan)
                self.assertEqual([n['end_tick'] for n in out],expected)
                self.assertTrue(all(86<=n['velocity']<=92 and n['natural_bass'] for n in out))

    def test_exclusions_and_invalid_digest(self):
        p = self.make()
        g = p['arrangements']['guitar']
        g['manual_locked_note_ids'] = ['one']
        g['attack_events'] = [dict(kind='strum',start_tick=1920)]
        self.assertTrue(all(80<=n['velocity']<=88 for n in audio.expanded_notes(p)))
        g['manual_locked_note_ids'] = []
        g['attack_events'] = []
        g['pure_strum_sections'] = [dict(section_id='s')]
        self.assertFalse(any(n.get('natural_bass') for n in audio.expanded_notes(p)))
        g['instrumental_voice_replay']['instrumental_evidence']['digest']='bad'
        with self.assertRaises(ValueError):
            audio.expanded_notes(p)

    def test_decay_and_string_cutoff(self):
        p = self.make()
        c = SongClock(p['accepted_vocal_project'])
        n = audio.expanded_notes(p)[0]
        old = dict(n, natural_bass=False)
        def wave(notes):
            return audio.guitar_buffer(notes,c,26000,[],10000,0)
        def energy(x):
            return float(np.sum(x[8500:12500]**2))
        self.assertGreater(energy(wave([n])),energy(wave([old])))
        after = dict(old, start_tick=960,end_tick=1400,velocity=0)
        stop = round(c.seconds(960)*10000)
        self.assertFalse(np.any(wave([n,after])[stop:]))
        self.assertFalse(np.any(wave([n])[round(c.seconds(n['end_tick'])*10000):]))


    def test_verified_tail_keeps_contiguous_visit_but_stops_at_jump(self):
        p = self.make()
        g = p['arrangements']['guitar']
        g['notes'].pop()
        g['notes'][0]['verified_ringout'] = True
        self.assertEqual(audio.expanded_notes(p)[0]['end_tick'],2040)
        plan = {'blocks':[dict(canonical_first=1,length_bars=1,occurrences=[dict(first=1),dict(first=2)]),
                          dict(canonical_first=3,length_bars=1,occurrences=[dict(first=3)])]}
        self.assertEqual(audio.expanded_notes(p,print_plan=plan)[0]['end_tick'],1920)


if __name__ == '__main__':
    unittest.main()
