"""Fresh generator replay produces the same stabilized guitar notes it exports."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from accompaniment_export import validate_midi, write_midi
from guitar_instrumental_expression import derive_expression
from guitar_rhythm_beams import verified_attack_durations
from score_export import read_json, save_json
from test_harmony_v2_round3 import fixture, note


class FreshRhythmTests(unittest.TestCase):
    def material(self):
        project = fixture()
        vocal = project['accepted_vocal_project']
        vocal['tempo_events'] = [{'tick': 0, 'bpm': 120}]
        vocal['notation']['key']['tonic'] = 'C'
        shared = project['shared_analysis']
        shared['sections'][0]['kind'] = 'intro'
        guitar = project['arrangements']['guitar']
        guitar['readable_harmony'] = [dict(id='C', name='C', start_tick=0, end_tick=1920,
                                          root_pc=0, bass_pc=0, quality='', pitch_classes=[0, 4, 7])]
        guitar['notes'] = [note('n', 5, 3, 'bass', 120, 480, section='intro', chord_id='C',
                                onset_origin='observed')]
        guitar['attack_events'] = [dict(start_tick=120, kind='pluck', note_ids=['n'])]
        guitar['instrument'] = 'guitar'
        return shared, project['accepted_vocal_project'], guitar, {'rest_intervals': []}

    def test_fresh_expression_replay_and_exported_midi_share_stabilized_note(self):
        shared, vocal, guitar, settings = self.material()
        guitar['configuration']['instrumental_rhythm_version'] = 2
        result, report = derive_expression(shared, vocal, guitar, settings)
        self.assertEqual(derive_expression(shared, vocal, guitar, settings), (result, report))
        self.assertEqual([n['start_tick'] for n in result['notes']], [0])
        self.assertIn('instrumental_rhythm_v2', report)
        self.assertEqual(verified_attack_durations(result), {0: result['notes'][0]['right_hand_duration_ticks']})
        with tempfile.TemporaryDirectory() as temp:
            midi = Path(temp) / 'guitar.mid'
            write_midi(midi, result, vocal)
            self.assertTrue(validate_midi(midi, result, vocal)['valid'])

    def test_unversioned_expression_seed_replays_legacy_attacks(self):
        source = self.material()
        result, report = derive_expression(*source)
        self.assertEqual(result['notes'], source[2]['notes'])
        self.assertEqual(result['attack_events'], source[2]['attack_events'])
        self.assertNotIn('instrumental_rhythm_v2', report)

    def test_fresh_finalizer_writes_public_audit_without_changing_midi_or_inputs(self):
        from delivery_manifest import write_manifest
        from generate_accompaniment import with_performing_edition
        shared, vocal, guitar, settings = self.material()
        guitar['configuration']['instrumental_rhythm_version'] = 2
        result, report = derive_expression(shared, vocal, guitar, settings)
        result['instrumental_expression'] = {'report': report}
        project = {'shared_analysis': shared, 'arrangements': {'guitar': result},
                   'accepted_vocal_project': vocal}
        with tempfile.TemporaryDirectory() as temp:
            stage = Path(temp)
            path = stage / 'project.json'
            save_json(path, project)
            write_midi(stage/'score.mid', result, vocal)
            write_manifest(stage)
            complete = with_performing_edition(lambda args: {})
            before = path.read_bytes()
            for edited, selection in [('existing.json', None), (None, 'right-hand.json')]:
                complete(SimpleNamespace(output=stage, edited_project=edited, right_hand_plan=selection))
                self.assertEqual(path.read_bytes(), before)
            complete(SimpleNamespace(output=stage, edited_project=None, right_hand_plan=None))
            final = read_json(path)
            self.assertEqual(final['instrumental_rhythm_v2'], report['instrumental_rhythm_v2'])
            self.assertTrue(validate_midi(stage/'score.mid', final['arrangements']['guitar'], vocal)['valid'])
