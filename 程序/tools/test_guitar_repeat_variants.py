"""Regression checks for a printed block that belongs to two repeat routes."""
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from xml.etree import ElementTree as ET
from unittest.mock import patch

from accompaniment_arrange import TUNING
from accompaniment_export import write_midi
from export_timing_revision import write_meter_events
from guitar_repeat_variants import (NS, append_variant_tabs, block_variants, svg_variant_addresses,
                                    validate_variant_tabs)
from printed_guitar_baseline import read_stationary_score
from score_audio_delivery import delivery_parts, validate_delivery_midi
from test_score_audio_delivery import note, project_with

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'HTML'))
from printing.engine import verify_variant_branches
from printing import input as print_input, jobs


def repeat_fixture():
    notes = [note('first', 480, 720, 4, 4, TUNING[4] + 4, 'harmony'),
             note('second', 2400, 2640, 4, 4, TUNING[4] + 4, 'harmony'),
             note('third', 4320, 4560, 4, 0, TUNING[4], 'harmony')]
    project = project_with(notes)
    bars = project['accepted_vocal_project']['timing']['measure_timeline']
    bars[-1].update(end_tick=5760, meter=[4, 4])
    vocal = project['accepted_vocal_project']
    vocal['statistics']['total_ticks'] = 5760
    vocal['timing']['knots'][-1]['quarter'] = 12
    block = {'id': 'N', 'canonical_first': 1, 'canonical_last': 1, 'length_bars': 1,
             'repeat_group': 'volta', 'occurrences': [{'first': n, 'pass': n} for n in (1, 2, 3)]}
    variant = {'canonical_measure': 1, 'source_measure': 3, 'pass': 2}
    plan = {'blocks': [block], 'actual_measure_timeline': bars, 'repeat_groups': [
        {'id': 'volta'}, {'id': 'ds', 'variant_bars': [variant]}]}
    return project, plan, block, variant


def tab(parent, n, x):
    group = ET.SubElement(parent, NS+'g', {'data-shared-tab':'true'})
    data = {'data-note-id':n['id'], 'data-string':str(n['string']), 'data-fret':str(n['fret']),
            'data-start-tick':str(n['start_tick'])}
    attack = ET.SubElement(group, NS+'g', data)
    ET.SubElement(attack, NS+'text', {'x':str(x)}).text = str(n['fret'])


class SharedRepeatVariantTests(unittest.TestCase):
    def test_matches_declared_source_visit_and_preserves_legacy_fallback(self):
        _,plan,block,variant = repeat_fixture()
        plan['repeat_groups'][0]['variant_bars'] = [deepcopy(variant),
                                                   {'canonical_measure':1,'source_measure':4,'pass':2},
                                                   {'canonical_measure':2,'source_measure':2,'pass':2}]
        self.assertEqual(block_variants(plan,block), [{**variant,'pass':3}])
        self.assertEqual(variant['pass'],2)
        legacy = {key:value for key,value in block.items() if key!='occurrences'}
        self.assertEqual([v['source_measure'] for v in block_variants(plan,legacy)], [3,4])
        legacy['repeat_group'] = 'missing'
        self.assertEqual(block_variants(plan,legacy), [])

    def test_cached_rows_redraw_on_missing_third_visit_and_fingerprint_tracks_the_helper(self):
        project, plan, _, _ = repeat_fixture()
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source, output = folder/'source', folder/'output'
            rows = source/'guitar/rows'
            rows.mkdir(parents=True)
            (output/'evidence').mkdir(parents=True)
            (source/'project.json').write_text(json.dumps(project),encoding='utf8')
            route = source/'guitar/repeat_plan.json'
            route.write_text(json.dumps(plan),encoding='utf8')
            row = rows/'repeat_001.svg'
            row.write_text('<svg/>',encoding='utf8')
            old = row.read_bytes()
            with patch.object(print_input.subprocess,'run') as run:
                destination, changed = print_input.notation_source(source,output,project)
            self.assertTrue(changed)
            run.assert_called_once()
            self.assertEqual(row.read_bytes(),old)
            self.assertEqual((destination/'project.json').read_bytes(),(source/'project.json').read_bytes())
            self.assertEqual((destination/'guitar/repeat_plan.json').read_bytes(),route.read_bytes())
        actual_sha = jobs.sha
        fingerprint = jobs.print_code_digest()
        with patch.object(jobs,'sha',side_effect=lambda p:'updated' if p.name=='guitar_repeat_variants.py' else actual_sha(p)):
            self.assertNotEqual(jobs.print_code_digest(),fingerprint)

    def test_third_visit_is_drawn_labeled_and_matches_written_midi(self):
        project,plan,block,_ = repeat_fixture()
        bars = plan['actual_measure_timeline']
        first,_,third = project['arrangements']['guitar']['notes']
        outer = ET.Element(NS+'svg', {'width':'230','height':'500'})
        wrapper = ET.SubElement(outer,NS+'g', {'class':'repeat-block','data-block-id':'N'})
        body = ET.SubElement(wrapper,NS+'g')
        label = ET.SubElement(body,NS+'text',{'y':'19'})
        label.text = '1'
        ET.SubElement(body,NS+'svg',{'data-vocal-pass':'1','data-shared-measure':'1','x':'50','width':'200'})
        tab(body,first,90)

        def render_row(project_arg, measures_arg, show_tabs, *, vocal_measures):
            self.assertIs(project_arg,project)
            self.assertEqual(measures_arg,[bars[2]])
            self.assertTrue(show_tabs)
            self.assertEqual(vocal_measures,[[bar] for bar in bars])
            result = ET.Element(NS+'svg', {'width':'230','height':'460'})
            tab(result,third,55)
            return ET.tostring(result,encoding='unicode')

        append_variant_tabs(outer,wrapper,project,plan,block,render_row,bars)
        self.assertEqual(svg_variant_addresses(outer),Counter({(1,3,3):1}))
        self.assertEqual(label.text,'1（第3遍见下方变奏）')
        self.assertIn('第3遍：第3小节',ET.tostring(outer,encoding='unicode'))
        self.assertTrue(validate_variant_tabs(project,plan,[{'guitar':ET.tostring(outer)}])['valid'])
        source = next(e for e in wrapper if e.get('data-repeat-variant-pass'))

        # Use the final print SVG attributes and actual TAB attacks consumed by the right-hand editor.
        final = ET.Element(NS+'svg')
        unit = ET.SubElement(final,NS+'g',{'data-print-measure':'1'})
        unit.append(deepcopy(body.find(NS+'g[@data-shared-tab]')))
        branch = ET.SubElement(unit,NS+'g',{'data-variant-canonical-measure':'1',
                                           'data-variant-source-measure':'3','data-variant-pass':'3'})
        branch.append(deepcopy(source.find(NS+'g[@data-shared-tab]')))
        self.assertEqual(verify_variant_branches([final],plan),
                         [{'canonical_measure':1,'source_measure':3,'occurrence':3}])
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            evidence = work/'printed/evidence'
            evidence.mkdir(parents=True)
            (evidence/'左手参考图.json').write_text(json.dumps({'grips':{}}),encoding='utf8')
            row = evidence/'row_01.svg'
            ET.ElementTree(final).write(row,encoding='utf8')
            paper = read_stationary_score(work,project,plan)
            self.assertEqual([x['printed_measure'] for x in paper],[1,1,3])
            track,vocal,meter = delivery_parts(project,print_plan=plan)
            paper_notes = Counter((bar['start_tick']+n['at'], bar['start_tick']+n['at']+n['length'],
                                   n['string'], n['fret'], TUNING[n['string']]+n['fret'])
                                  for bar,visit in zip(bars,paper) for n in visit['notes'])
            self.assertEqual(paper_notes,Counter((n['start_tick'],n['end_tick'],n['string'],n['fret'],n['pitch_midi'])
                                                 for n in track['notes']))
            midi = work/'score.mid'
            write_midi(midi,track,vocal)
            write_meter_events(midi,meter)
            self.assertEqual(validate_delivery_midi(midi,track,vocal,meter)['note_count'],3)
            branch.set('data-variant-pass','2')
            ET.ElementTree(final).write(row,encoding='utf8')
            with self.assertRaisesRegex(ValueError,'变奏'):
                verify_variant_branches([final],plan)
            with self.assertRaisesRegex(ValueError,'遍次'):
                read_stationary_score(work,project,plan)


if __name__=='__main__':
    unittest.main()
