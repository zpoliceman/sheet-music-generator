"""防止重编擦掉低音交接、未定位歌词消失，或留下半份导出。"""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT / 'desktop'))
from guitar_section_patterns import _editable_bars
from prepare_vocal_print import lyric_review_rows
from lyrics_word_anchor_recovery import word_anchor_jobs


class ChordBassLineTests(TestCase):
    @staticmethod
    def passage(basses, roots):
        from chord_bass_line import mark_bass_lines
        windows = []
        for i, pitch in enumerate(basses):
            vector = [0.] * 12
            if pitch is not None:
                vector[pitch] = .85
            windows.append(dict(start_tick=i*480, end_tick=(i+1)*480, bass_chroma=vector))
        mark_bass_lines(windows, [dict(root_pc=root) for root in roots])
        return windows

    def test_clear_descending_bass_survives_a_one_beat_chord(self):
        from chord_bass_line import span_bass
        windows = self.passage([7, 6, 4], [7, 2, 4])
        self.assertEqual(span_bass(windows, 480, 960, 2, [2, 6, 9]), 6)
        self.assertEqual(span_bass(windows, 480, 960, 2, [2, 5, 9]), 2)
        self.assertEqual(span_bass(windows, 0, 1440, 2, [2, 6, 9]), 2)

    def test_passing_tone_gap_and_isolated_peak_keep_root(self):
        from chord_bass_line import clear_bass
        for pitches, roots in (([7, 6, 4], [2, 2, 2]), ([None, 6, 4], [7, 2, 4]),
                               ([7, 6, 7], [7, 2, 7]), ([None, 6, None], [2, 2, 2])):
            self.assertIsNone(self.passage(pitches, roots)[1]['bass_line_pc'])
        weak = dict(bass_chroma=[.45, .40]+[0.]*10)
        self.assertIsNone(clear_bass(weak))
        self.assertIsNone(clear_bass(dict(bass_chroma=[1.]+[0.]*11, below_harmonic_analysis_energy_floor=True)))

    def test_held_bass_spans_a_chord_change(self):
        from chord_bass_line import span_bass
        windows = self.passage([7, 7, 7], [7, 0, 0])
        self.assertEqual(span_bass(windows, 480, 1440, 0, [0, 4, 7]), 7)

    def test_two_quieter_beats_confirm_direction_but_cannot_create_an_inversion_alone(self):
        from chord_bass_line import mark_bass_lines
        roots = [7, 7, 2, 2, 4]
        choices = [dict(root_pc=r) for r in roots]
        windows = self.passage([7, 7, 6, 6, 4], roots)
        for window in windows[:2]:
            window['bass_chroma'][7] = .49
        mark_bass_lines(windows, choices)
        self.assertEqual(windows[2]['bass_line_pc'], 6)
        for window in windows[2:4]:
            window['bass_chroma'][6] = .49
        mark_bass_lines(windows, choices)
        self.assertIsNone(windows[2]['bass_line_pc'])

    def test_sung_phrase_keeps_the_recorded_chord_on_its_instrumental_tail(self):
        from source_accompaniment_quality import guard_harmony
        key = dict(tonic_pc=0)
        c = dict(id='sung', name='C', root_pc=0, quality='', bass_pc=0, key=key,
                 pitch_classes=[0, 4, 7], start_tick=0, end_tick=960)
        g = dict(c, id='recorded', name='G', root_pc=7, bass_pc=7, pitch_classes=[7, 11, 2])
        windows = self.passage([None, None], [7, 7])
        shared = dict(harmony=[g], harmony_windows=windows, method=dict(bass_line_policy_version=1),
                      sections=[dict(kind='vocal', start_tick=0, end_tick=460),
                                dict(kind='interlude', start_tick=460, end_tick=960)])
        with patch('accompaniment_analysis.SongClock', return_value=SimpleNamespace(seconds=lambda tick: tick/960)):
            chords, _ = guard_harmony(shared, {}, [c])
        self.assertEqual([(h['start_tick'], h['name']) for h in chords], [(0, 'C'), (480, 'G')])

    def test_guitar_rearrangement_can_use_root_and_rejects_an_unrelated_low_note(self):
        from guitar_readable_arrangement import SourceEvidence
        evidence = SourceEvidence.__new__(SourceEvidence)
        evidence.shared = dict(method=dict(bass_line_policy_version=1),
                               harmony_windows=self.passage([7, 6, 4], [7, 2, 4]))
        chord = dict(root_pc=2, pitch_classes=[2, 6, 9])
        for bass, allowed in [(2, True), (6, True), (9, False)]:
            self.assertEqual(evidence.bass_allowed(dict(chord, bass_pc=bass), 480, 960), allowed)
import worker


class ScoreRegressionTests(TestCase):
    def test_listened_pluck_requires_the_heard_notes_and_exact_extra(self):
        from reviewed_guitar_picking import verified_reviews
        from unittest.mock import patch
        chord = dict(id='c',name='Gm7',start_tick=0,end_tick=480,start_seconds=1.,end_seconds=2.)
        base = dict(start_tick=0,end_tick=240,string=6,fret=3,pitch_midi=43,velocity=76)
        spec = dict(start_tick=0,end_tick=240,string=4,fret=3,pitch_midi=53)
        review = dict(key='heard',chord_id='c',sounding_chord='Gm7',start_tick=0,end_tick=480,
                      start_seconds=1.,end_seconds=2.,base_plucks=[[0,240,6,3,43,76]],extra=spec,choice='B')
        extra = dict(spec,velocity=68,role='harmony',reviewed_pluck_id='heard',section_paired_pluck=True,right_hand_token='4')
        g = dict(applied_picking_reviews=['heard'],notes=[base,extra],readable_harmony=[chord])
        project = dict(arrangements={'guitar':g},shared_analysis={'input_binding':{}})
        with patch('reviewed_guitar_picking.for_recording',return_value={'picking_reviews':[review]}):
            self.assertEqual(verified_reviews(project),[review])
            extra['end_tick'] += 1
            with self.assertRaises(ValueError):verified_reviews(project)
            g['notes'] = [base]
            with self.assertRaises(ValueError):verified_reviews(project)
            review['choice']='A'
            self.assertEqual(verified_reviews(project),[review])
            base['velocity'] -= 1
            with self.assertRaises(ValueError):verified_reviews(project)

    def test_one_picking_change_must_help_without_losing_a_required_note_in_another_bar(self):
        from guitar_chord_picking import _choose_slots
        pitches = {2: 2, 3: 5}
        rows = {'first': dict(played=[7,10,2], required={7,10,5}, supported={5}),
                'again': dict(played=[7,10,2], required={7,10,2}, supported={5})}
        slots = {1: [('first',2,set()), ('again',2,set())]}
        self.assertEqual(_choose_slots(rows,slots,pitches), {})
        rows['again']['required'] = {7,10,5}
        self.assertEqual(_choose_slots(rows,slots,pitches), {1:3})
        rows['again']['supported'] = set()
        self.assertEqual(_choose_slots(rows,slots,pitches), {})
        rows['again']['supported'] = {5}
        slots[1][0] = ('first',2,{3})
        self.assertEqual(_choose_slots(rows,slots,pitches), {})

    def test_phrase_match_includes_rounded_threshold_and_the_last_word(self):
        from lyrics_align_phrases import reliable_line_match, segment_word_end
        self.assertTrue(reliable_line_match(dict(kind='match', weighted_edit_ratio=.1+.2)))
        self.assertFalse(reliable_line_match(dict(kind='match', weighted_edit_ratio=.301)))
        self.assertFalse(reliable_line_match(dict(kind='skip', weighted_edit_ratio=0)))
        segment = dict(start=63., end=65.04, words=[
            dict(start=65., end=65.57), dict(start=68., end=71.)])
        self.assertEqual(segment_word_end(segment), 65.57)
        self.assertEqual(segment_word_end(dict(start=1., end=2.)), 2.)

    def test_heard_word_and_background_voice_use_different_notation(self):
        from listening_reviews import apply_reviewed_lyrics
        from score_export import map_unpitched_lyrics
        chars = [dict(text=word,index=i,line_index=0) for i,word in enumerate('微风')]
        note = dict(lyric_index=1, line_index=0, anchor=True, pitch_midi=68)
        voice = dict(lyrics=dict(characters=chars),quantized_notes=[note],events=[],
                     lyric_mapping=dict(unmapped_character_indices=[0,1],mapped_characters=0,mapping=[]))
        quiet = dict(mode='quiet',first_index=0,text='微',line_text='微风',times=[[0.,.2,.04,.18]])
        omitted = dict(mode='omitted',first_index=1,text='风',line_text='微风',reason='background_only')
        self.assertEqual(apply_reviewed_lyrics(voice,[dict(quiet,line_text='微雨')]), [])
        voice['unpitched_lyric_cues'] = apply_reviewed_lyrics(voice,[quiet,omitted])
        map_unpitched_lyrics(voice)
        self.assertEqual(voice['lyric_mapping']['unpitched_character_indices'], [0])
        self.assertEqual(voice['lyric_mapping']['mapped_characters'], 1)
        self.assertEqual(chars[1]['human_review']['reason'], 'background_only')
        self.assertIsNone(note['lyric_index'])
        self.assertEqual(note['pitch_midi'], 68)
        self.assertEqual(lyric_review_rows(voice), [])

    def test_reviewed_slow_bar_keeps_each_observed_piano_beat(self):
        from listening_reviews import reviewed_clock
        rows=[dict(start_seconds=i,end_seconds=i+2.,start_tick=960*i,end_tick=960*(i+2),
                   meter=[4,4],pickup=False) for i in (0,2,4,6)]
        knots=[dict(seconds=i*.5,quarter=float(i)) for i in range(17)]
        changed=reviewed_clock(dict(measure_timeline=rows,knots=knots),
                               [dict(start=0.,end=6.,bars=[[0.,4,4],[3.,4,4]],
                                     performed_beats={'3.0':[3.5,4.2,5.]})])
        self.assertEqual([m['start_seconds'] for m in changed['measure_timeline']],[0.,3.,6.])
        observed=[(k['seconds'],k['quarter']) for k in changed['knots'] if 3.<=k['seconds']<6.]
        self.assertEqual(observed,[(3.,4.),(3.5,5.),(4.2,6.),(5.,7.)])
        from tempo_display import reviewed_tempo_text
        voice=dict(first_source_meter_correction=dict(listening_sections=[dict(performed_beats={'3.0':[3.5,4.2,5.]})]))
        self.assertEqual(reviewed_tempo_text(voice,changed['measure_timeline'][1]),'渐慢')
        self.assertEqual(reviewed_tempo_text(voice,changed['measure_timeline'][0]),'')
        with self.assertRaises(ValueError):
            reviewed_clock(dict(measure_timeline=rows,knots=knots),
                           [dict(start=0.,end=2.,bars=[[0.,4,4]],performed_beats={'0.0':[1.,.5,1.5]})])

    def test_repeated_english_vocalization_keeps_one_sustained_note(self):
        from listening_reviews import apply_reviewed_lyrics, map_reviewed_sustains
        chars=[dict(index=i,text=w,line_index=0 if i<2 else 1) for i,w in enumerate(('Wu','Wu','就'))]
        note=dict(lyric_index=0,start_seconds=1.,end_seconds=3.)
        voice=dict(lyrics=dict(characters=chars),quantized_notes=[note],events=[note],
                   lyric_mapping=dict(unmapped_character_indices=[1],mapped_characters=1,
                                      mapping=[dict(character_index=0,event_ids=['held'])]))
        apply_reviewed_lyrics(voice,[dict(mode='sustain',first_index=1,text='Wu',line_text='WuWu')])
        map_reviewed_sustains(voice)
        map_reviewed_sustains(voice)
        self.assertEqual(voice['lyric_mapping']['unmapped_character_indices'],[])
        self.assertEqual(voice['lyric_mapping']['mapped_characters'],2)
        self.assertEqual(voice['lyric_mapping']['mapping'][-1]['sustained_event_ids'],['held'])
        self.assertNotIn('Wu', ''.join(lyric_review_rows(voice)).split('<b>【')[-1].split('】')[0])

    def test_moved_verse_releases_the_note_under_the_previous_line(self):
        from listening_reviews import apply_reviewed_lyrics
        chars = [dict(index=0, line_index=0, text='我'), dict(index=1, line_index=1, text='在')]
        notes = [dict(lyric_index=1, line_index=1, start_seconds=1., end_seconds=1.5, pitch_midi=60),
                 dict(lyric_index=None, line_index=None, start_seconds=30., end_seconds=30.5, pitch_midi=62)]
        voice = dict(lyrics=dict(characters=chars), quantized_notes=notes)
        previous = dict(mode='sung', first_index=0, text='我', line_text='我', times=[[1.,1.5,1.1,1.4]])
        moved = dict(mode='sung', first_index=1, text='在', line_text='在', relocated=True,
                     times=[[30.,30.5,30.1,30.4]])
        self.assertEqual(apply_reviewed_lyrics(voice,[previous,moved]),[])
        self.assertEqual([(n['lyric_index'],n['pitch_midi']) for n in notes],[(0,60),(1,62)])

    def test_reviewed_syllables_can_share_one_performed_pitch(self):
        from listening_reviews import apply_reviewed_lyrics
        chars=[dict(index=i,line_index=0,text=text) for i,text in enumerate('她呼')]
        note=dict(id='note1',source_note_id='note1',start_seconds=1.,end_seconds=1.48,
                  pitch_midi=60,lyric_index=0,line_index=0)
        voice=dict(lyrics=dict(characters=chars),quantized_notes=[note])
        review=dict(mode='measured',first_index=0,text='她呼',line_text='她呼',
                    times=[[1.,1.22,1.04,1.22],[1.22,1.49,1.28,1.49]])
        for _ in range(2):
            self.assertEqual(apply_reviewed_lyrics(voice,[review]),[])
            left,right=voice['quantized_notes']
            self.assertEqual([left['lyric_index'],right['lyric_index']],[0,1])
            self.assertEqual([left['pitch_midi'],right['pitch_midi']],[60,60])
            self.assertEqual((left['start_seconds'],left['end_seconds'],right['end_seconds']),(1.,right['start_seconds'],1.48))
            self.assertEqual(left['source_note_id'],right['source_note_id'])

    def test_print_groups_adjacent_unpitched_words_but_retains_both_times(self):
        from score_export import printed_lyric_cues
        cues=[dict(character_index=i,text=s,start_tick=t,start_seconds=a,end_seconds=b,label='音高待定')
              for i,s,t,a,b in [(4,'多',20,.12,.18),(5,'想',40,.18,.31),(7,'去',120,.39,.52)]]
        voice=dict(unpitched_lyric_cues=cues)
        self.assertEqual([x['text'] for x in printed_lyric_cues(voice,0,100)],['多想'])
        self.assertEqual([x['text'] for x in printed_lyric_cues(voice,30,140)],['想','去'])
        self.assertEqual([c['text'] for c in cues],['多','想','去'])

    def test_xml_keeps_the_second_chord_within_a_bar(self):
        from accompaniment_export import grip_harmonies
        chords = [dict(name='Gm7', start_tick=0, end_tick=960),
                  dict(name='Bbm', start_tick=960, end_tick=1920)]
        regions = [dict(mode='chord_grip', start_tick=0, end_tick=1440),
                   dict(mode='instrumental', start_tick=1440, end_tick=1920)]
        self.assertEqual([(t,h['name']) for t,h in grip_harmonies(chords,regions,0,1920)],
                         [(0,'Gm7'), (960,'Bbm')])

    def test_phrase_reuse_can_only_add_a_seventh_over_a_triad_with_source_support(self):
        from chord_conventions import source_triad_for_uncertain_seventh
        source = dict(root_pc=10, bass_pc=10, quality='m', start_tick=0, end_tick=960, name='Bbm')
        chord = {**source, 'quality': 'm7'}
        rows = [dict(root_pc=10, quality='m7', score=2.81), dict(root_pc=10, quality='m', score=2.80)]
        chroma = [0.] * 12
        chroma[10] = .40
        window = dict(start_tick=0, end_tick=960, candidates=rows, chroma=chroma)
        shared = dict(method={'retain_source_triad_on_uncertain_seventh': True}, harmony=[source], harmony_windows=[window])
        self.assertEqual(source_triad_for_uncertain_seventh(shared, chord), 'm')
        chroma[8] = .30
        self.assertIsNone(source_triad_for_uncertain_seventh(shared, chord))
        chroma[8] = .03
        rows[0]['score'] = 3.1
        self.assertIsNone(source_triad_for_uncertain_seventh(shared, chord))
        rows[0]['score'] = 2.81
        window['end_tick'] = 480
        self.assertIsNone(source_triad_for_uncertain_seventh(shared, chord))

    def test_triple_pickup_keeps_its_meter_in_xml_and_midi(self):
        from xml.etree import ElementTree as ET
        import mido
        import export_timing_revision as export
        bars = [{'number': 1, 'start_tick': 0, 'end_tick': 480, 'meter': [3,4], 'pickup': True},
                {'number': 2, 'start_tick': 480, 'end_tick': 1920, 'meter': [3,4], 'pickup': False}]
        voice = {'timing': {'meter': [3,4]}, 'quantized_notes': []}
        def local_xml(_):
            return ET.fromstring('<score><part><measure><attributes><time><beats>3</beats>'
                                 '<beat-type>4</beat-type></time></attributes></measure></part></score>')
        with (patch.object(export, 'measure_timeline', return_value=bars),
              patch.object(export, 'local_view', return_value=(voice, {}, None)),
              patch.object(export.score, 'build_musicxml', side_effect=local_xml)):
            xml = export.build_xml({'accepted_vocal_project': voice})
        self.assertEqual(xml.findtext('part/measure/attributes/time/beats'), '3')
        self.assertEqual(xml.find('part/measure').get('implicit'), 'yes')
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'score.mid'
            midi = mido.MidiFile()
            midi.add_track()
            midi.save(path)
            self.assertEqual(export.write_meter_events(path, bars), [(0,3,4)])

    def test_new_syllable_can_start_during_a_held_note(self):
        from source_timing_revision import place_syllables_on_tied_notes
        chars = [dict(index=4, start_seconds=1.98, phonemes=[
            dict(role='nucleus', start_seconds=2.04, end_seconds=2.35)])]
        events = [dict(lyric_index=4, piece_id='held', start_tick=t, duration_ticks=50, ties=ties)
                  for t, ties in [(150, ['start']), (200, ['stop'])]]
        changed = place_syllables_on_tied_notes(events, chars, lambda tick: tick / 100)
        self.assertEqual(changed[0]['printed_tick'], 200)
        self.assertEqual([e['lyric_index'] for e in events], [None,4])
        self.assertEqual([e['duration_ticks'] for e in events], [50,50])

    def test_a_leading_note_cannot_steal_the_next_syllable(self):
        from source_joint_vocal import release_notes_before_syllable
        chars = [dict(index=0, start_seconds=10., phonemes=[
            dict(role='nucleus', start_seconds=10.1, end_seconds=10.4)])]
        notes = [dict(id='lead', lyric_index=0, start_seconds=8.5, end_seconds=10.02),
                 dict(id='sung', lyric_index=0, start_seconds=10.02, end_seconds=10.4)]
        self.assertFalse(release_notes_before_syllable(notes[:1], chars))
        changes = release_notes_before_syllable(notes, chars)
        self.assertEqual([row['id'] for row in changes], ['lead'])
        self.assertIsNone(notes[0]['lyric_index'])
        self.assertEqual(notes[0]['end_seconds'], 10.02)
        self.assertEqual(notes[1]['lyric_index'], 0)

    def test_a_short_chord_can_retain_a_complete_left_hand_grip(self):
        from guitar_full_grips import candidates, validate_shape, TUNING
        chord = dict(root_pc=1, bass_pc=1, quality='m', name='C#m', pitch_classes=[1,4,8])
        strings = (1,4,5)
        self.assertFalse(candidates(chord, 0, 45, strings))
        _, shape, bass = candidates(chord, 0, 45, strings, allow_omitted_plucked_tones=True)[0]
        self.assertTrue(validate_shape(chord, shape))
        heard = {(TUNING[s] + shape['frets'][str(s)]) % 12 for s in (bass, *strings)}
        self.assertLess(heard, set(chord['pitch_classes']))

    def test_short_chord_picking_order_prefers_a_low_grip_with_the_same_notes(self):
        from guitar_full_grips import candidates
        from guitar_section_patterns import _coverage_cost
        chord = dict(root_pc=2, bass_pc=6, quality='', name='D/F#', pitch_classes=[2,6,9],
                     start_tick=0, end_tick=480)
        timeline = [dict(start_tick=0, end_tick=480)]

        def cost(second_string):
            rows = candidates(chord, 0, 43, (second_string, 2, 1))
            pattern = dict(tokens=['B', str(second_string)], step=240)
            return _coverage_cost(pattern, [chord], [rows], dict(measures=[1]), {1}, timeline)

        high, low = cost(3), cost(4)
        self.assertEqual(high[:2], (0, 0))
        self.assertEqual(low, (0, 0, 0, 0))
        self.assertGreater(high, low)

    def test_open_b_minor_seventh_keeps_its_four_tones_with_f_sharp_bass(self):
        from guitar_full_grips import candidates, validate_shape
        chord = dict(root_pc=11, bass_pc=6, quality='m7', name='Bm7/F#', pitch_classes=[11,2,6,9])
        rows = candidates(chord, 0, 43, (3,4,2,1))
        self.assertTrue(any(max(shape['frets'].values()) <= 2 and bass == 6 and validate_shape(chord, shape)
                            for _, shape, bass in rows))

    def test_missing_root_waits_until_the_protected_bass_string_is_free(self):
        from guitar_right_hand_patterns import complete_quality
        chord = dict(id='em7', root_pc=4, pitch_classes=[4,7,11,2], start_tick=0, end_tick=960)
        frets = {'6':0, '4':0, '3':0, '2':0}
        mapping = {'B':6, '3':4, '2':3, '1':2}
        notes = [dict(id=f'upper_{i}',chord_id='em7',start_tick=240*i,end_tick=240*(i+1),
                      string=mapping[t],pitch_midi=pitch,role='harmony',right_hand_token=t,
                      pattern_baseline_frets=frets,pattern_string_map=mapping,
                      right_hand_pattern_id='arp_4_4_up',right_hand_slot=i)
                 for i,(t,pitch) in enumerate([('3',50),('2',55),('1',59),('3',50)])]
        held = dict(string=6,pitch_midi=43,start_tick=0,end_tick=480)
        complete_quality({'harmony':[chord]},notes,[],[],0,100,fixed_notes=[held])
        self.assertEqual((notes[-1]['start_tick'],notes[-1]['string'],notes[-1]['pitch_midi']),(480,6,40))
        self.assertEqual(held['end_tick'],480)

    def test_low_inversion_keeps_each_chord_tone_and_the_sounding_bass(self):
        from guitar_full_grips import candidates, song_grip, validate_shape, TUNING
        chord = dict(root_pc=4, bass_pc=8, quality='', name='E/G#', pitch_classes=[4,8,11])
        old = dict(song_grip(4,'',8,1))
        _, shape, bass = candidates(chord,1,43,(3,2),fixed_grip='compact')[0]
        self.assertGreater(max(old.values()),4)
        self.assertLessEqual(max(shape['frets'].values()),4)
        self.assertTrue(validate_shape(chord,shape))
        self.assertEqual((TUNING[bass]+1+shape['frets'][str(bass)])%12,8)
        self.assertEqual({(TUNING[int(s)]+1+f)%12 for s,f in shape['frets'].items()}, {4,8,11})

    def test_song_grip_is_independent_of_picking_order_and_bass_register(self):
        from guitar_full_grips import candidates
        from guitar_pattern_selection import _shape
        chord = dict(root_pc=2, bass_pc=2, quality='', name='D', pitch_classes=[2,6,9])
        expected = {'4':0, '3':2, '2':3, '1':2}
        for order, target in [((3,2,1),38), ((4,3,2,1),55)]:
            rows = candidates(chord, 0, target, order, fixed_grip=True)
            self.assertEqual([s['frets'] for _,s,_ in rows], [expected])
        selected, _ = _shape(chord, 0, ['B','1'], {'configuration':{'song_grips_version':1}}, 0)
        self.assertEqual(selected['frets'], expected)

    def test_shared_low_strings_only_merge_with_continuous_harmony(self):
        from guitar_song_chords import one_chord, same_plucks
        key = {'tonic_pc':7,'fifths':1}
        left = dict(id='a',root_pc=2,quality='',bass_pc=6,pitch_classes=[2,6,9],key=key,
                    start_tick=0,end_tick=480,start_seconds=0.,end_seconds=.5)
        right = dict(left,id='b',root_pc=11,quality='m7',pitch_classes=[11,2,6,9],
                     start_tick=480,end_tick=960,start_seconds=.5,end_seconds=1.)
        notes = [dict(start_tick=0,end_tick=240,string=6,fret=2,pitch_midi=42),
                 dict(start_tick=240,end_tick=480,string=4,fret=0,pitch_midi=50)]
        self.assertTrue(same_plucks(left,right,notes,0))
        self.assertFalse(same_plucks(left,right,[notes[0],dict(notes[1],string=2,fret=3,pitch_midi=62)],0))
        merged = one_chord(left,right,dict(left,pitch_classes=[2,6,9,4]),notes=notes)
        self.assertEqual((merged['root_pc'],merged['bass_pc'],merged['end_tick']), (2,6,960))
        self.assertIsNone(one_chord(left,right,None,notes=[]))
        self.assertEqual(one_chord(left,right,None,notes=notes)['root_pc'],11)
        self.assertIsNone(one_chord(left,dict(right,bass_pc=11),left,notes=notes))

    def test_pickup_does_not_shift_the_following_chord_changes(self):
        from beat_phase_alignment import display_measure
        from phrase_harmony_plan import chord_change_beats
        measures = [{'start_tick': a, 'end_tick': b, 'pickup': p, 'meter': meter}
                    for a,b,p,meter in [(0,480,True,[4,4]), (480,2400,False,[4,4]), (2400,3840,False,[3,4])]]
        starts, downbeats, half = chord_change_beats(measures)
        self.assertEqual(starts, [0,480,2400])
        self.assertEqual(downbeats, {480,2400})
        self.assertEqual(half, {1440})
        voice = {'timing': {'measure_timeline': measures}}
        self.assertEqual(display_measure(voice, 1), '弱起')
        self.assertEqual(display_measure(voice, 2), '1')

    def test_tied_major_and_major_seventh_support_only_the_shared_tones(self):
        from guitar_harmony_coverage import source_candidates
        chord = dict(id='A', start_tick=0, end_tick=480, pitch_classes=[0,4,7,11], bass_pc=0, root_pc=0, quality='maj7')
        rows = [dict(root_pc=0,quality=q,pitch_classes=pcs,score=score)
                for q,pcs,score in [('maj7',[0,4,7,11],2.81), ('',[0,4,7],2.80)]]
        project = {'arrangements': {'guitar': {'readable_harmony':[chord]}},
                   'shared_analysis':{'harmony':[chord], 'harmony_windows':[dict(start_tick=0,end_tick=480,candidates=rows)]}}
        self.assertEqual(source_candidates(project)['A']['common_pitch_classes'], [0,4,7])

    def test_one_missing_chord_does_not_add_an_isolated_pluck(self):
        from guitar_section_pairs import add_section_pairs
        from copy import deepcopy
        bars = [{'start_tick': i*1920, 'end_tick': (i+1)*1920} for i in range(3)]
        notes = [dict(id=str(i), start_tick=b['start_tick'], end_tick=b['start_tick']+240, string=1,
                      chord_id=str(i), stable_vocal_pattern_id='example') for i,b in enumerate(bars)]
        charts = [dict(b, stable_vocal_shape_key=True, capo=0, frets={'1':0,'2':1}, fingers={'1':0,'2':1}) for b in bars]
        section = dict(id='chorus', tokens=['1'], step_ticks=240, arranged_measures=[1,2,3])
        guitar = dict(fingering_diagrams=charts,notes=notes,attack_events=[{'start_tick':n['start_tick'],'note_ids':[n['id']]} for n in notes],
                      section_patterns={'sections':[section]},readable_reuse={'rhythm_plans':[deepcopy(section)]})
        for affected in ((1,), (0, 1)):
            current = deepcopy(guitar)
            project = {'arrangements':{'guitar':current}, 'accepted_vocal_project':{}}
            rows = [dict(chord_id=str(i), missing_pitch_classes=[0] if i in affected else [], actual_pitch_classes=[0,4]) for i in range(3)]
            support = {str(i): {'common_pitch_classes':[0,4]} for i in range(3)}
            with patch('guitar_section_pairs.assess', return_value={'windows':rows}), patch('guitar_section_pairs.source_candidates',return_value=support), patch('guitar_section_pairs.measure_timeline',return_value=bars), patch('guitar_section_pairs.grip_position_path',return_value={'valid':True,'positions':[]}), patch('guitar_section_pairs.motion_plan',return_value={}):
                audit = {'sections':[deepcopy(section)], 'new_vocal_notes':3}
                add_section_pairs(project, audit)
                self.assertFalse(add_section_pairs(project, audit, fill_remaining=True))
            paired = [n['start_tick'] for n in current['notes'] if n.get('section_paired_pluck')]
            self.assertEqual(paired, [] if len(affected)==1 else [0,1920,3840])

    def test_word_recovery_requires_a_unique_context_and_skips_reviewed_lyrics(self):
        text = '春江潮水连海平'
        chars = [dict(index=i, line_index=0, text=ch, start_seconds=None, end_seconds=None) for i, ch in enumerate(text)]
        words = [dict(word=ch, start=i*.3, end=(i+1)*.3, probability=.95) for i, ch in enumerate(text)]
        reference = {'source': {'duration_seconds': 10}}
        def plan(chars, words):
            anchor = {'result': {'segments': [{'words': words}]}}
            return word_anchor_jobs(chars, anchor, str, reference, 0, {'windows': 0, 'crop_seconds': 0})
        self.assertEqual(plan(chars, words)[0]['reference_text'], text)
        self.assertEqual(plan(chars, words + words), [])
        self.assertEqual(plan(chars, [dict(word='春', start=None)]), [])
        for char in chars:
            char['human_review'] = {'status': 'user_confirmed_elided'}
        self.assertEqual(plan(chars, words), [])

    def test_automatic_bass_may_yield_its_string_at_an_identified_chord_change(self):
        from continuous_accompaniment_seed import _fresh_entry_release
        chord = dict(id='entry', start_tick=480, end_tick=960, root_pc=5,
                     bass_pc=5, quality='m7', pitch_classes=[5, 8, 0, 3])
        shared = dict(harmony=[chord], sections=[dict(kind='vocal', start_tick=0, end_tick=960)])
        original = dict(id='held', start_tick=240, end_tick=600, pitch_midi=44,
                        string=6, fret=4, role='bass')
        arrangement = dict(vocal_entry_prototype_source={'notes_sha256': 'test'})
        def release(note):
            return _fresh_entry_release(shared, arrangement, note, [480], {'held': original}, 'source')
        self.assertIsNone(release(original))
        shared['method'] = {'automatic_bass_change_entries': ['entry']}
        result = release(original)
        self.assertEqual((result['new_end_tick'], result['previous_pitch_midi'],
                          result['pitch_midi'], result['string']), (480, 44, 41, 6))
        self.assertIsNone(release(dict(original, manual_locked=True)))
        self.assertIsNone(release(dict(original, end_tick=720)))

    def test_handover_preserves_held_and_next_attack_across_barline(self):
        voice = {'timing': {'meter': [4, 4]}, 'statistics': {'total_ticks': 5760, 'bar_ticks': 1920}}
        def note(identity, start, end):
            return dict(id=identity, role='bass', section='vocal', start_tick=start, end_tick=end)
        guitar = {'notes': [note('held', 1680, 1920), note('new', 1920, 2160), note('free', 3840, 4080)],
                 'continuous_boundary_releases': [{'vocal_entry_handover_version': 1, 'note_id': 'held',
                                                   'original_attack_tick': 1680, 'new_end_tick': 1920}]}
        song = {'arrangements': {'guitar': guitar}, 'accepted_vocal_project': voice, 'shared_analysis': {}}
        with patch('guitar_section_patterns.SourceEvidence') as evidence:
            evidence.return_value.at.return_value = {}
            bars, reasons = _editable_bars(song, [{'measures': [1, 2, 3]}])
        self.assertEqual(bars, {3})
        self.assertEqual([r['measure'] for r in reasons], [1, 2])

    def test_missing_lyric_prints_with_context_and_preserves_repeats(self):
        chars = [dict(index=i, text=c, line_index=0) for i, c in enumerate('来抱抱我呀')]
        chars[-1]['human_review'] = {'status': 'user_confirmed_elided'}
        vocal = {'lyrics': {'characters': chars}, 'events': [{'lyric_index': 0}, {'lyric_index': 3}]}
        rows = lyric_review_rows(vocal)
        self.assertEqual(len(rows), 1)
        self.assertIn('来<b>【抱抱】</b>我', rows[0])
        self.assertNotIn('【呀】', rows[0])

    def test_failed_copy_never_publishes_a_partial_score(self):
        with TemporaryDirectory() as where:
            root = Path(where)
            task_file, project = root / 'task.json', root / 'project.json'
            worker.write(task_file, {'title': '验证曲', 'project_path': str(project)})
            dest = root / 'export'
            def print_files(command, log):
                files = log.parent / 'files'
                files.mkdir()
                (files / 'guitar.pdf').write_bytes(b'guitar')
                worker.write(files / 'desktop_export.json', {'passed': True, 'files': [
                    {'kind': 'pdf', 'path': 'guitar.pdf', 'sha256': worker.sha(files / 'guitar.pdf')},
                    {'kind': 'pdf', 'path': 'voice.pdf', 'sha256': 'unavailable'}]})
            op = SimpleNamespace(request={'destination': str(dest)}, result={}, update=lambda *args: None, command=print_files)
            with patch.object(worker, 'ROOT', root), patch.object(worker, 'task_path', return_value=task_file), patch.object(worker, 'versions', return_value=[{'path': str(project)}]):
                with self.assertRaises(FileNotFoundError):
                    worker.export(op, task_file)
            self.assertEqual(list(dest.iterdir()), [])
            self.assertNotIn('last_export', worker.read(task_file))

