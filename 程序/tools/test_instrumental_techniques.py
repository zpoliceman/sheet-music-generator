"""Stage 4a. Mechanics, final printed geometry, the shared oscillator, replay and editing."""
from copy import deepcopy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

import numpy as np
import soundfile as sf

from accompaniment_analysis import SongClock
from accompaniment_arrange import TUNING
from accompaniment_export import _synthesis_buffer, synthesize, write_midi
from export_timing_revision import render_row, write_meter_events
from guitar_finger_continuity import can_apply_technique, validate_finger_continuity
from guitar_performance_actions import (performance_measure_signature, technique_endpoint_note_ids,
                                        validate_effective_bindings)
from guitar_tab_marks import performance_print_view
from guitar_technique_notation import (NS, read_visible_techniques, verify_techniques, technique_collisions)
from instrumental_techniques import plan_instrumental_techniques as plan
from instrumental_finalization_v2 import finish_generated_guitar, replay_final_project, _performance_digest
from test_guitar_tab_marks import score_fixture, C
from test_instrumental_rhythm_v2 import score, note
from test_score_audio_delivery import project_with
import score_audio_delivery as audio

with patch.object(sys,'path',[str(Path(__file__).resolve().parents[1]/'HTML'),*sys.path]):
    from printing import performance
    from printing.layout import styled_tab, tab_top_padding
    from printing.notation import warp


def lead(tick, fret, finger, string=1, length=120, **extra):
    return note(tick,'instrumental_melody',string,length,section='intro',finger=finger,
                fret=fret,pitch_midi=TUNING[string]+fret,**extra)


def phrase(*positions, length=120, first=0):
    return [lead(first+i*length, fret, finger, length=length) for i,(fret,finger) in enumerate(positions)]


def make(*positions, **options):
    p=score(phrase(*positions, **options),count=2)
    g=p['arrangements']['guitar']
    g['instrument']='guitar'
    return p,g


class PlanningTests(unittest.TestCase):
    def test_open_fretted_both_slides_and_chain(self):
        for positions,kinds in (
                ([(0,0),(2,2)],['hammer_on']), ([(1,1),(3,3)],['hammer_on']),
                ([(3,3),(1,1)],['pull_off']), ([(2,2),(0,0)],['pull_off']),
                ([(3,2),(5,2)],['slide']), ([(5,2),(3,2)],['slide']),
                ([(1,1),(3,3),(1,1)],['hammer_on','pull_off'])):
            with self.subTest(positions=positions):
                p,g=make(*positions)
                before=deepcopy(g['notes'])
                events=plan(p)
                self.assertEqual([t['kind'] for t in events],kinds)
                self.assertTrue(all(t['reason'] and t['right_hand_reattack'] is False for t in events))
                self.assertEqual(events,plan(p))
                self.assertEqual(g['notes'],before)
                self.assertTrue(validate_effective_bindings(g)['valid'])
                self.assertTrue(validate_finger_continuity(g,p['accepted_vocal_project'])['valid'])
                self.assertEqual(len(technique_endpoint_note_ids(g)),len(positions))

    def test_mechanics_and_held_notes(self):
        for kind, positions, extra in (
                ('hammer_on',[(1,1),(3,1)],[]),
                ('hammer_on',[(1,1),(3,3)],[note(120,string=3,fret=4,finger=1)]),
                ('hammer_on',[(1,1),(3,3)],[note(180,string=3,fret=6,finger=4)]),
                ('pull_off',[(3,3),(1,1)],[note(0,string=3,fret=2,finger=1,length=60)]),
                ('slide',[(0,0),(3,3)],[]),
                ('slide',[(1,1),(3,1)],[note(0,string=3,fret=6,finger=4,length=240)]),
                ('slide',[(3,2),(5,2)],[note(0,string=3,fret=4,finger=3,length=240)])):
            with self.subTest(kind=kind,positions=positions,extra=extra):
                p,g=make(*positions)
                a,b=g['notes']
                g['notes'].extend(extra)
                base=validate_finger_continuity(g,p['accepted_vocal_project'])
                self.assertTrue(base['valid'])
                self.assertFalse(can_apply_technique(base['timeline'],a,b,kind,clock=SongClock(p['accepted_vocal_project'])))
                if not (kind=='hammer_on' and a['finger']==b['finger'] or positions[0][0]==0):
                    self.assertEqual(plan(p),[])

    def test_barre_and_release_to_open(self):
        for a,b in [((3,3),(0,0)), ((1,1),(3,1))]:
            p,g=make(a,b)
            g['finger_barres']=[dict(start_tick=0,end_tick=120,finger=1,fret=1,low_string=1,high_string=3)]
            self.assertEqual(plan(p),[])

    def test_section_boundaries_and_locks(self):
        for key in ('locked','user_locked','manual_locked','lock_fingering','locked_fields','reviewed_pluck_id',
                    'selection_action_id','manual','reviewed'):
            for index in (0,1):
                p,g=make((0,0),(2,2))
                g['notes'][index][key]=['finger'] if key=='locked_fields' else True
                self.assertFalse(plan(p),key)
        for kind in ('intro','interlude','outro','instrumental','vocal','verse'):
            p,g=make((0,0),(2,2))
            p['shared_analysis']['sections'][0]['kind']=kind
            for n in g['notes']:
                n['section']=kind
            self.assertEqual(len(plan(p)),int(kind not in ('vocal','verse')))
        for key in ('locked_note_ids','manual_locked_note_ids','pure_strum_sections','selected_pattern_actions'):
            p,g=make((3,3),(1,1))
            g[key]=[g['notes'][0]['id']] if key.endswith('ids') else [dict(start_tick=0,end_tick=960)]
            self.assertEqual(plan(p),[],key)
        p,g=make((0,0),(2,2))
        p['shared_analysis']['sections'][0]['end_tick']=120
        self.assertFalse(plan(p))

    def test_not_a_single_unaccented_target(self):
        for change in ('accent','string','gap','capo','other','measure','same','span','phrase'):
            p,g=make((1,1),(3,3),first=1800 if change=='measure' else 0)
            a,b=g['notes']
            if change=='accent': b['melody_accent']=True
            if change=='string': b.update(string=2,finger=1)
            if change=='gap': a['end_tick']-=1
            if change=='capo': g['configuration']['capo_segments']=[dict(start_tick=120,capo_fret=2)]
            if change=='other': g['notes'].append(note(120,string=3,finger=0))
            if change=='same': b['fret']=1
            if change=='span': b['fret']=5
            if change=='phrase': g['notes'].insert(1,lead(60,0,0,string=2,length=60))
            self.assertEqual(plan(p),[],change)

    def test_clock_and_eighth_benefit(self):
        for length,seconds,rise,expected in ((120,2,.95,1),(120,6,.1,0),(240,2,.2,1),
                                             (240,2,.95,0),(240,3,.1,0),(480,1,.0,0)):
            p,g=make((1,1),(3,3),length=length)
            g['notes'][1]['attack_rise']=rise
            p['accepted_vocal_project']['timing']['knots'][-1]['seconds']=seconds*2
            self.assertEqual(len(plan(p)),expected,(length,seconds,rise))

    def test_two_links_per_bar_and_sixteenths_first(self):
        p,g=make((1,1),(3,3),(1,1),(3,3),(1,1))
        g['notes']+=phrase((0,0),(2,2),first=840)+phrase((0,0),(2,2),first=1920)
        self.assertEqual([t['start_tick'] for t in plan(p)],[0,120,1920])
        g['notes']=phrase((0,0),(2,2),length=240)+phrase((1,1),(3,3),(1,1),first=960)
        self.assertEqual([t['start_tick'] for t in plan(p)],[960,1080])

    def test_reject_only_conflicting_addition(self):
        p,g=make((1,1),(3,3),(1,1))
        original=deepcopy(g['notes'])
        def validate(*args,techniques=(),**kwargs):
            if len(techniques)==2:
                return dict(valid=False,errors=['冲突'])
            return validate_finger_continuity(*args,techniques=techniques,**kwargs)
        with patch('instrumental_techniques.validate_finger_continuity',side_effect=validate):
            self.assertEqual([t['kind'] for t in plan(p)],['hammer_on'])
        self.assertEqual(g['notes'],original)


def rendered():
    p,bars=score_fixture()
    g=p['arrangements']['guitar']
    g.pop('selected_pattern_actions')
    p['shared_analysis']['sections'][0]['kind']='intro'
    g['notes']=(phrase((0,0),(2,2),(0,0))+phrase((3,2),(5,2),(3,2),first=1920))
    events=plan(p)
    raw=ET.fromstring(render_row(p,bars,guitar=True))
    final=ET.Element(NS+'svg')
    for i,tab in enumerate(raw.findall(NS+'g[@data-shared-tab="true"]')):
        final.append(styled_tab(tab,lambda x:x*1.31,40+i*150,0,800,True))
    measures=[]
    for bar in bars:
        a,z=bar['start_tick'],bar['end_tick']
        notes=[dict(at=n['start_tick']-a,length=120,string=n['string'],fret=n['fret'])
               for n in g['notes'] if a<=n['start_tick']<z]
        measures.append(dict(grips=[dict(at=0,grip=C)],notes=notes,editable=False))
    form=performance_print_view(dict(measures=measures),bars,g)
    form['_grip_windows']=performance.grip_windows(form,bars,g)
    svg=performance.row_svg(dict(starts=[0],length=2,name=''),0,2,form,bars,
        [SimpleNamespace(sung=False)]*2,[[],[]],[0,0],([],.1,6.,0.),6.,[0.,0.,0.],
        [{120:16.,240:30.},{120:15.,240:29.}],420.,420.,SimpleNamespace(draw=lambda *args:''),0)
    return raw,final,ET.fromstring(svg),bars,g,events


def notation_fixture(pairs, others, *, repeats=1):
    from score_export import key_definition

    def tab_note(tick, string, fret, finger, duration):
        result = lead(tick, fret, finger, min(5, string), length=duration)
        result.update(id=f'{tick}-{string}', string=string, pitch_midi=TUNING[string]+fret)
        return result

    notes, links = [], []
    for visit in range(repeats):
        shift = visit*5760
        group = [tab_note(shift+t, s, f, int(bool(f)), length) for t, s, f, length in others]
        for string, kind, (a, b), (f, h) in pairs:
            left, right = tab_note(a+shift, string, f, int(bool(f)), b-a), tab_note(b+shift, string, h, 2, 240)
            group += [left, right]
            links.append(dict(id=f"legato_{a+shift}_{string}", kind=kind, from_note_id=left['id'], to_note_id=right['id'],
                              string=string, from_fret=f, to_fret=h, from_finger=left['finger'], to_finger=right['finger'],
                              start_tick=a+shift, target_tick=b+shift, measure=1+3*visit, right_hand_reattack=False))
        notes.extend(reversed(group) if visit else group)
    project = score(notes, count=3*repeats, rebarred=True)
    guitar = project['arrangements']['guitar']
    guitar.update(instrument='guitar', instrumental_techniques=links)
    voice = project['accepted_vocal_project']
    bars = voice['timing']['measure_timeline']
    voice.update(notation=dict(key=key_definition('C'), jianpu_reference_midi=60), title='六线谱联动检查',
                 lyric_mapping=dict(mapped_characters=0, character_count=0), lyrics=dict(characters=[]),
                 tempo_events=[dict(tick=0, bpm=120)],
                 events=[dict(id=f"r{bar['number']}", measure=bar['number'], kind='rest', type='whole', dots=0,
                              grace=False, pitch_midi=None, ties=[], start_tick=bar['start_tick'],
                              end_tick=bar['end_tick'], duration_ticks=1920) for bar in bars])
    measures = [dict(grips=[dict(at=0, grip=C)], notes=sorted([
        dict(at=n['start_tick']-b['start_tick'], length=n['end_tick']-n['start_tick'],
             string=n['string'], fret=n['fret'])
        for n in notes if b['start_tick'] <= n['start_tick'] < b['end_tick']], key=lambda n: (n['at'], n['string'])))
                for b in bars]
    form = dict(measures=measures, blocks=[dict(starts=list(range(0, len(bars), 3)), length=3, name='')],
                route=[dict(block=0, visit=i) for i in range(repeats)], write_repeated_bars=True)
    return project, guitar, bars, form


class NotationTests(unittest.TestCase):
    def test_grouped_cue_counts_every_visible_character(self):
        voice=dict(unpitched_lyric_cues=[dict(character_index=i,text=c) for i,c in enumerate('轻唱',6)])
        self.assertEqual(list(performance.grouped_lyric_indices(voice,[(6,7,'轻唱（轻声）')])),[6,7])
        with self.assertRaises(ValueError):
            list(performance.grouped_lyric_indices(voice,[(6,7,'轻（轻声）')]))

    def test_both_paths_and_distorted_columns(self):
        raw,final,form,bars,g,events=rendered()
        self.assertEqual([t['kind'] for t in events],['hammer_on','pull_off','slide','slide'])
        self.assertGreater(tab_top_padding(raw),24)
        from guitar_reading_load import page_metrics
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/'score.html'
            path.write_text('<section class="score-row">'+ET.tostring(raw,'unicode')+'</section>',encoding='utf8')
            self.assertEqual(page_metrics(path)['tab_attacks'],len(g['notes']))
        for tree in (raw,final,form,warp(raw,lambda x:1.17*x+2,tab=True)):
            visible,errors=read_visible_techniques(tree,g)
            self.assertEqual(errors,[])
            self.assertEqual(visible,[t['id'] for t in events])
            self.assertEqual(verify_techniques([tree],g,bars,{1:1,2:2})['endpoints'],8)

    def test_geometry_and_visible_ink_independent_of_metadata(self):
        raw,final,form,bars,g,_=rendered()
        for tree in (final,form):
            for change in ('cross','letter','shift','hide','arc','direction','remove'):
                bad=deepcopy(tree)
                link=bad.find('.//*[@data-technique-id]')
                if change=='cross':
                    bad.find('.//*[@data-note-id]/'+NS+'text' if tree is final else './/*[@data-technique-note-id]').text='×'
                if change=='letter': link[1].text='P'
                if change=='shift': link[1].set('x','0')
                if change=='hide': link[0].set('display','none')
                if change=='arc': link[0].set('d','M 0 0 L 1 1')
                if change=='direction':
                    path=bad.find(".//*[@data-technique-kind='slide']/"+NS+'path')
                    coords=path.get('d').split()
                    coords[2],coords[-1]=coords[-1],coords[2]
                    path.set('d',' '.join(coords))
                if change=='remove':
                    next(p for p in bad.iter() if link in list(p)).remove(link)
                with self.assertRaises(ValueError,msg=change):
                    verify_techniques([bad],g,bars,{1:1,2:2})

    def test_browser_collision_readback(self):
        from platform_runtime import CHROME
        from playwright.sync_api import sync_playwright
        _,final,form,_,_,_=rendered()
        with sync_playwright() as tool:
            browser=tool.chromium.launch(executable_path=CHROME,headless=True)
            page=browser.new_page()
            final.set('width','1200')
            final.set('height','340')
            page.set_content('<div class="music-row">'+ET.tostring(final,'unicode')+'</div>'+ET.tostring(form,'unicode'))
            self.assertEqual(technique_collisions(page),[])
            page.evaluate("""() => {const t=document.querySelector('[data-technique-id] text');
                                 t.parentNode.parentNode.appendChild(t.cloneNode(true))}""")
            self.assertTrue(technique_collisions(page))
            browser.close()

    def test_short_double_digit_slides_choose_valid_clearance_in_both_directions(self):
        from guitar_technique_notation import _placement_clear, technique_group
        for frets in ((10, 12), (12, 10)):
            with self.subTest(frets=frets):
                _, guitar, bars, form = notation_fixture(
                    [(4, 'slide', (480, 600), frets)], [(540, 3, 0, 60), (540, 5, 0, 60)])
                staged = performance_print_view(form, bars, guitar)
                staged['_grip_windows'] = performance.grip_windows(staged, bars, guitar)
                source = dict(staged['_technique_sources'][0][0], _technique_layout=(('above', 'inside', 0, False),))
                with self.assertRaisesRegex(ValueError, '字母缺少净空'):
                    technique_group(source, 50, 63.5, 28, performance=True)
                svg = ET.fromstring(performance.row_svg(form['blocks'][0], 0, 3, staged, bars,
                    [SimpleNamespace(sung=False)]*3, [[], [], []], [0,0,0], ([], .1, 6., 0.), 8.,
                    [0., 0., 0., 0.], [{480:50, 540:56.75, 600:63.5}, {}, {}], 630., 630.,
                    SimpleNamespace(draw=lambda *args:''), 0))
                mark = svg.find('.//*[@data-technique-id]')
                self.assertTrue(_placement_clear(mark, 28, .405))
                self.assertEqual(verify_techniques([svg], guitar, bars, {1:1, 2:2, 3:3})['marks'], 1)

    def test_simultaneous_marks_and_low_string_rhythm_are_checked_in_chromium(self):
        from platform_runtime import CHROME
        from playwright.sync_api import sync_playwright

        cases = (
            ([(2, 'hammer_on', (480, 600), (0, 1)), (4, 'hammer_on', (480, 600), (0, 2))], [(540, 1, 0, 60)]),
            ([(6, 'hammer_on', (480, 600), (0, 2))], [(540, 5, 3, 60)]),
        )
        with sync_playwright() as tool:
            browser = tool.chromium.launch(executable_path=CHROME, headless=True)
            page = browser.new_page()
            for pairs, others in cases:
                with self.subTest(pairs=pairs):
                    project, guitar, bars, form = notation_fixture(pairs, others)
                    html, *_ = performance.html_document(project, form, bars, 210., '')
                    raw = render_row(project, bars[:1], guitar=True)
                    for content in (html, '<section class="score-row">'+raw+'</section>'):
                        page.set_content(content)
                        page.evaluate('document.fonts.ready')
                        self.assertEqual(technique_collisions(page), [])
                        rows = page.locator('svg:has(>g[data-technique-id]), svg:has(>g[data-shared-tab])')
                        roots = [ET.fromstring(s) for s in rows.evaluate_all(
                            'rows=>rows.map(r=>new XMLSerializer().serializeToString(r))')]
                        self.assertEqual(verify_techniques(roots, guitar, bars, {1:1, 2:2, 3:3})['marks'], len(pairs))
                    page.set_content(html)
                    if len(pairs) > 1:
                        page.evaluate("""() => {
                            const [a,b]=document.querySelectorAll('[data-technique-id] text');
                            for(const k of ['x','y'])b.setAttribute(k,a.getAttribute(k));
                        }""")
                        self.assertTrue(any(r[1] == 'H' for r in technique_collisions(page)))
                    else:
                        page.evaluate("""() => {
                            const path=document.querySelector('[data-technique-id] path');
                            const p=path.getPointAtLength(path.getTotalLength()/2);
                            const beam=path.closest('svg').querySelector('[data-beam-level]');
                            const stem=path.closest('svg').querySelector('[data-rhythm-tick]');
                            for(const k of ['y1','y2'])beam.setAttribute(k,p.y);
                            for(const k of ['x1','x2'])stem.setAttribute(k,p.x);
                            stem.setAttribute('y1', p.y-2);
                        }""")
                        self.assertTrue(any(r[1] == 'line' for r in technique_collisions(page)))
                        forged = ET.fromstring(page.locator('svg.score-staff').first.evaluate(
                            'r=>new XMLSerializer().serializeToString(r)'))
                        self.assertTrue(any('谱面图形相碰' in error for error in read_visible_techniques(forged, guitar)[1]))
            browser.close()

    def test_shared_visits_with_different_note_order_keep_one_printed_staff(self):
        project, guitar, bars, form = notation_fixture(
            [(2, 'hammer_on', (480, 600), (0, 1)), (4, 'hammer_on', (480, 600), (0, 2))], [], repeats=2)
        form['shared_original_picking'] = 2
        staged = performance_print_view(form, bars, guitar)
        self.assertEqual(staged['measures'][0], staged['measures'][3])
        self.assertEqual(staged['measures'][0]['grips'][0]['grip']['_technique_marks'],
                         {480:[(2, 0), (4, 0)], 600:[(2, 1), (4, 2)]})
        html, *_ = performance.html_document(project, form, bars, 210., '')
        self.assertEqual(html.count('data-technique-id='), 2)

    def test_hidden_letters_and_strokes_fail_svg_and_browser_readback(self):
        from platform_runtime import CHROME
        from playwright.sync_api import sync_playwright

        _, final, _, bars, guitar, _ = rendered()
        with sync_playwright() as tool:
            browser = tool.chromium.launch(executable_path=CHROME, headless=True)
            page = browser.new_page()
            for part, attr, value in (
                    ('group','style','opacity:0'), ('parent','style','opacity:0.0 !important'),
                    ('group','visibility','collapse'), ('path','style','stroke:none'),
                    ('path','stroke-opacity','0.0'), ('group','style','stroke-opacity:0.0'),
                    ('letter','style','fill:none'), ('letter','fill-opacity','0%'),
                    ('parent','style','fill-opacity:0.0')):
                with self.subTest(part=part, attr=attr, value=value):
                    root = deepcopy(final)
                    mark = root.find('.//*[@data-technique-id]')
                    parent = next(n for n in root.iter() if mark in list(n))
                    node = {'group':mark, 'parent':parent, 'path':mark[0], 'letter':mark[1]}[part]
                    node.set(attr, value)
                    with self.assertRaises(ValueError):
                        verify_techniques([root], guitar, bars, {1:1, 2:2})
                    page.set_content('<div class="music-row">'+ET.tostring(root,'unicode')+'</div>')
                    self.assertIn([mark.get('data-technique-id'), 'invisible'], technique_collisions(page))
            browser.close()

    def test_printed_techniques_clear_midpoint_crosses_and_frets(self):
        from guitar_print_guides import chart_library
        from platform_runtime import CHROME
        from playwright.sync_api import sync_playwright
        from score_export import key_definition

        cases = (('hammer_on', 4, (0, 2), (0, 2), True, False),
                 ('pull_off', 4, (2, 0), (2, 0), False, False),
                 ('slide', 4, (2, 4), (2, 2), True, False),
                 ('slide', 4, (4, 2), (2, 2), True, True),
                 ('hammer_on', 1, (0, 2), (0, 2), False, False),
                 ('pull_off', 6, (2, 0), (2, 0), True, False),
                 ('slide', 6, (4, 2), (2, 2), True, False))
        with TemporaryDirectory() as tmp, sync_playwright() as tool:
            browser = tool.chromium.launch(executable_path=CHROME, headless=True)
            page = browser.new_page()
            page.emulate_media(media='print')
            for kind, string, frets, fingers, cross, crowded in cases:
                with self.subTest(kind=kind, string=string, crowded=crowded):
                    begin, stop = (810, 990) if string == 6 else (840, 960)
                    a = lead(begin, frets[0], fingers[0], min(string, 5), length=stop-begin)
                    b = lead(stop, frets[1], fingers[1], min(string, 5), length=240)
                    if string == 6:
                        for n in (a, b):
                            n.update(id=f"{n['start_tick']}-6", string=6, pitch_midi=TUNING[6]+n['fret'])
                    notes = [a, b]
                    if string > 1:
                        fret = C['frets'][string-1] if cross else 2
                        notes.append(lead(900, fret, int(fret > 0), string-1, length=90))
                    if crowded:
                        notes.append(lead(900, C['frets'][string+1], 3, string+1, length=90))
                    project = score(notes, count=3, rebarred=True)
                    guitar = project['arrangements']['guitar']
                    guitar.update(instrument='guitar', instrumental_techniques=[
                        dict(id=f'legato_{begin}_{string}', kind=kind, from_note_id=a['id'], to_note_id=b['id'],
                             string=string, from_fret=frets[0], to_fret=frets[1],
                             from_finger=fingers[0], to_finger=fingers[1], start_tick=begin, target_tick=stop,
                             measure=1, right_hand_reattack=False)])
                    voice = project['accepted_vocal_project']
                    bars = voice['timing']['measure_timeline']
                    voice.update(notation=dict(key=key_definition('C'), jianpu_reference_midi=60),
                                 title='技巧净空', lyric_mapping=dict(mapped_characters=0, character_count=0),
                                 lyrics=dict(characters=[]), tempo_events=[dict(tick=0, bpm=120)],
                                 events=[dict(id=f"r-{bar['number']}", measure=bar['number'], kind='rest',
                                              type='whole', dots=0, grace=False, pitch_midi=None, ties=[],
                                              start_tick=bar['start_tick'], end_tick=bar['end_tick'], duration_ticks=1920)
                                         for bar in bars])
                    raw = ET.fromstring(render_row(project, bars[:1], guitar=True, guide_charts=chart_library(project)))
                    print_row = ET.Element(NS+'svg', dict(viewBox='0 0 1200 240', width='1200', height='240'))
                    tab = raw.find(NS+'g[@data-shared-tab="true"]')
                    columns = {n['start_tick']: float(tab.find(
                        f"{NS}g[@data-note-id='{n['id']}']/{NS}text").get('x')) for n in notes}
                    source, middle, end = (columns.get(t) for t in (begin, 900, stop))
                    if middle is None:
                        middle = (source+end)/2

                    def print_x(x):
                        width = middle-source if x <= middle else end-middle
                        return 260+(x-middle)*26/width

                    print_row.append(styled_tab(tab, print_x, 50, 0, 1000, True))
                    ordinary = ('<section class="score-row">'+ET.tostring(raw, 'unicode')+'</section>'
                                '<div class="music-row">'+ET.tostring(print_row, 'unicode')+'</div>')
                    measures = [dict(grips=[dict(at=0, grip=C)],
                                     notes=[dict(at=n['start_tick'], length=n['end_tick']-n['start_tick'],
                                                 string=n['string'], fret=n['fret']) for n in notes] if i == 0 else [])
                                for i in range(3)]
                    form = dict(measures=measures, blocks=[dict(starts=[0], length=3, name='')],
                                route=[dict(block=0, visit=0)], write_repeated_bars=True)
                    singing, *_ = performance.html_document(project, form, bars, 210., '')
                    display = {1:1, 2:2, 3:3}
                    for tree in (raw, print_row):
                        self.assertEqual(verify_techniques([tree], guitar, bars, display)['marks'], 1)
                    for filename, html, selector in (
                            ('score.html', ordinary, '.music-row>svg'),
                            ('弹唱谱.html', singing, 'svg.score-staff')):
                        file = Path(tmp)/filename
                        file.write_text('<meta charset="utf-8">'+html, encoding='utf-8')
                        page.goto(file.as_uri())
                        page.evaluate('document.fonts.ready')
                        self.assertEqual(technique_collisions(page), [], msg=filename)
                        markup = page.locator(selector).evaluate_all(
                            'rows => rows.map(r => new XMLSerializer().serializeToString(r))')
                        trees = [ET.fromstring(row) for row in markup]
                        self.assertEqual(verify_techniques(trees, guitar, bars, display)['marks'], 1)
                        link = page.locator(selector+' [data-technique-id]')
                        if string == 4 and not crowded:
                            glyph = page.locator(selector+' [data-note-id="900-3"] text' if filename == 'score.html'
                                                 else selector+' [data-tab^="1/900/3/"]')
                            self.assertEqual(glyph.text_content(), '×' if cross else '2')
                        if string == 1:
                            self.assertIsNone(link.get_attribute('data-technique-placement'))
                        elif string == 6 and filename == '弹唱谱.html':
                            self.assertGreater(page.get_by_text('·', exact=True).count(), 0)
                        if kind == 'hammer_on' and string == 4 and filename == '弹唱谱.html':
                            # Restore the pre-fix baseline at the same physical midpoint.
                            link.evaluate("""g => {
                                const y=+g.parentNode.querySelectorAll('.tab-string-line')[3].getAttribute('y1');
                                g.querySelector('text').setAttribute('y', y-4.05);
                            }""")
                            self.assertTrue(any(issue[1] == '×' for issue in technique_collisions(page)))
                    if string == 4 and not crowded:
                        tampered = deepcopy(print_row)
                        group = tampered.find('.//*[@data-technique-id]')
                        group.set('data-technique-placement', 'above' if group.get('data-technique-placement') == 'below' else 'below')
                        with self.assertRaises(ValueError):
                            verify_techniques([tampered], guitar, bars, display)
            browser.close()


class AudioTests(unittest.TestCase):
    def project(self,*positions):
        p=project_with(phrase(*positions))
        g=p['arrangements']['guitar']
        g.update(configuration=dict(capo_fret=0))
        self.assertEqual(len(plan(p)),len(positions)-1)
        return p,g,p['accepted_vocal_project']

    def test_hammer_and_pull_transients(self):
        for pair in (((0,0),(2,2)),((3,3),(1,1))):
            p,g,v=self.project(*pair)
            left,right=audio.expanded_notes(p)
            self.assertAlmostEqual(right['velocity']/left['velocity'],.82,delta=.01)
            clock=SongClock(v)
            origin=clock.seconds(120)
            rate=audio.SAMPLE_RATE
            def render(n):
                return audio.guitar_buffer([n],clock,round(.1*rate),[],rate,origin)
            # Isolate the second note so the previous string's ringing tail
            # doesn't count as a new pick transient.
            soft=render(right)
            hard=render(dict(right,legato_in=None))
            self.assertLess(np.linalg.norm(soft[:350]),np.linalg.norm(hard[:350])*.45)
            self.assertLess(np.linalg.norm(np.diff(soft[:350])),np.linalg.norm(np.diff(hard[:350]))*.4)
            self.assertGreater(np.linalg.norm(soft[1200:]),np.linalg.norm(hard[1200:])*.7)
            self.assertLess(np.linalg.norm(np.diff(soft[1200:])),np.linalg.norm(np.diff(hard[1200:]))*.85)

    def test_both_slides_phase_and_real_waveform(self):
        for pair in (((3,2),(5,2)),((5,2),(3,2))):
            p,g,v=self.project(*pair)
            clock=SongClock(v)
            rate=audio.SAMPLE_RATE
            notes=audio.expanded_notes(p)
            n=round((clock.seconds(120)-clock.seconds(0))*rate)
            phase=audio._slide_phase(notes,clock,rate,n*2)
            freq=np.diff(phase)*rate/(2*np.pi)
            f1,f2=[440*2**((note['pitch_midi']-69)/12) for note in notes]
            self.assertAlmostEqual(freq[30],f1,places=6)
            self.assertAlmostEqual(freq[-30],f2,places=6)
            self.assertLess(abs(freq[n]-np.sqrt(f1*f2)),.05)
            self.assertLess(np.max(np.abs(np.diff(freq))),.05)
            wave=audio.guitar_buffer(notes,clock,2*n,[],rate,clock.seconds(0))
            self.assertLess(np.max(np.abs(np.diff(wave[n-1800:n+1800]))),.025)
            # Upward zero crossings of the rendered tone, independent of the phase helper.
            zeros=np.flatnonzero((wave[1:]>0)&(wave[:-1]<=0))
            crossings=zeros-wave[zeros]/(wave[zeros+1]-wave[zeros])
            actual=rate/np.diff(crossings)
            centres=(crossings[:-1]+crossings[1:])/2
            for at in (n-2500,n,n+2500):
                j=np.argmin(abs(centres-at))
                self.assertAlmostEqual(actual[j],freq[round(centres[j])],delta=.3)
            sliced,_=_synthesis_buffer(g,v,rate,start_tick=120,end_tick=240)
            np.testing.assert_allclose(sliced[:n-1],wave[n:2*n-1],atol=1e-6)

    def test_shared_render_and_midi(self):
        for positions in (((1,1),(3,3),(1,1)),((2,2),(4,2),(2,2)),((2,2),(4,4),(5,4))):
            p,g,v=self.project(*positions)
            track,vocal,bars=audio.delivery_parts(p)
            clock=SongClock(v)
            wave,origin=_synthesis_buffer(g,v,audio.SAMPLE_RATE)
            expected=audio.guitar_buffer(track['notes'],clock,len(wave),[],audio.SAMPLE_RATE,origin)
            np.testing.assert_array_equal(wave,expected)
            self.assertEqual([(n['pitch_midi'],n['start_tick'],n['end_tick']) for n in g['notes']],
                             [(n['pitch_midi'],n['start_tick'],n['end_tick']) for n in track['notes']])
            with TemporaryDirectory() as temp:
                path=Path(temp)
                synthesize(path/'preview.wav',g,v,audio.SAMPLE_RATE)
                sample,rate=sf.read(path/'preview.wav')
                self.assertLessEqual(np.max(abs(sample)),.92)
                final=audio.synthesize_guitar_samples(track['notes'],clock,len(sample),[])
                np.testing.assert_allclose(final[:,0],sample,atol=.00004)
                files=audio.deliver(p,path,'sample',guitar_only=True)
                self.assertLessEqual(audio.validate_mp3(files['guitar_audio'],audio.audio_frames(clock)),.92)
                for src in (track,g):
                    midi=path/'test.mid'
                    write_midi(midi,src,vocal)
                    write_meter_events(midi,bars)
                    expected_track=deepcopy(track)
                    if src is g:
                        # The editor keeps source dynamics on attacks with the right hand.
                        velocity=g['notes'][0]['velocity']
                        for n in expected_track['notes']:
                            if n.get('legato_in'):
                                velocity=round(velocity*(.85 if n['legato_in']=='slide' else .82))
                            n['velocity']=velocity
                    self.assertEqual(audio.validate_delivery_midi(midi,expected_track,vocal,bars)['note_count'],3)

    def test_loud_signal_is_attenuated_before_encoding(self):
        t=np.arange(audio.SAMPLE_RATE)/audio.SAMPLE_RATE
        wave=np.repeat((1.5*np.sin(t*2*np.pi*659))[:,None],2,axis=1)
        with TemporaryDirectory() as temp:
            path=Path(temp)/'peak.mp3'
            audio.write_mp3(path,wave)
            self.assertLessEqual(audio.validate_mp3(path,len(wave)),.92)


class BindingTests(unittest.TestCase):
    @staticmethod
    def seed(folder):
        from test_harmonic_drum_adaptive import source_project
        from harmonic_drum_adaptive import refresh_shared
        from test_instrumental_pure_strum import example
        from test_instrumental_v2 import observed
        p,_,cache=source_project(folder)
        v=p['accepted_vocal_project']
        shared=p['shared_analysis']=refresh_shared(p['shared_analysis'],v,(cache.parent,))
        demo,gate,melody=example()
        shared['sections']=demo['shared_analysis']['sections']
        shared['measure_textures']=[dict(x,kind='arpeggio') for x in demo['shared_analysis']['measure_textures']]
        melody['notes']=[observed(t,pitch,119,.35 if t%480 else .88)
                         for t,pitch in zip(range(0,960,120),(64,65,67,65,64,67,65,64))]
        return p,gate,melody

    def test_transaction_rolls_back_if_planning_fails(self):
        from instrumental_rhythm_v2 import prepare_default_instrumentals
        with TemporaryDirectory() as temp:
            p,gate,m=self.seed(Path(temp))
            before=deepcopy(p)
            with patch('instrumental_arrangement_v2.build_entry_gate',return_value=gate), \
                 patch('instrumental_arrangement_v2.extract_melody',return_value=m), \
                 patch('instrumental_techniques.plan_instrumental_techniques',side_effect=ValueError('拒绝技巧')):
                with self.assertRaisesRegex(ValueError,'拒绝技巧'):
                    prepare_default_instrumentals(p,source_dir=Path(temp))
            self.assertEqual(p,before)

    def test_no_evidence_replay_cannot_look_for_a_new_cache(self):
        with TemporaryDirectory() as temp:
            folder=Path(temp)
            p,_,_=self.seed(folder)
            with patch('instrumental_arrangement_v2.build_entry_gate',return_value={}), \
                 patch('instrumental_arrangement_v2.extract_melody',return_value={}):
                finish_generated_guitar(p,folder,folder/'可编辑工程',voice_policy_version='3.2')
            g=p['arrangements']['guitar']
            self.assertNotIn('instrumental_evidence',g['instrumental_voice_replay'])
        with patch('instrumental_arrangement_v2.build_entry_gate',side_effect=AssertionError('门控')), \
             patch('instrumental_arrangement_v2.extract_melody',side_effect=AssertionError('旋律')):
            _,check=replay_final_project(p['shared_analysis'],p['accepted_vocal_project'],g)
        self.assertTrue(check['instrumental_arrangement_replayed'])

    def test_recompute_rejects_forged_fields_even_with_new_digest(self):
        with TemporaryDirectory() as temp:
            folder=Path(temp)
            p,gate,m=self.seed(folder)
            with patch('instrumental_arrangement_v2.build_entry_gate',return_value=gate), \
                 patch('instrumental_arrangement_v2.extract_melody',return_value=m):
                # Force the existing embedded-seed mode so even the temporary
                # source directory can disappear before replay.
                finish_generated_guitar(p,folder,folder/'可编辑工程',voice_policy_version='3.2')
            g=p['arrangements']['guitar']
            self.assertEqual(len(g['instrumental_techniques']),2)
        def replay(track):
            return replay_final_project(p['shared_analysis'],p['accepted_vocal_project'],track)[1]
        with patch('instrumental_arrangement_v2.build_entry_gate',side_effect=AssertionError('门控')), \
             patch('instrumental_arrangement_v2.extract_melody',side_effect=AssertionError('旋律')), \
             patch('harmonic_drum_adaptive.read_cached_feature',side_effect=AssertionError('缓存')), \
             patch('polyphonic_ir_v3.load_ymt3_cache',side_effect=AssertionError('多音缓存')):
            self.assertTrue(replay(g)['instrumental_arrangement_replayed'])
            for field in (*g['instrumental_techniques'][0],'remove','policy','version'):
                with self.subTest(field=field):
                    forged=deepcopy(g)
                    binding=forged['instrumental_voice_replay']
                    protocol=binding['performance_protocol']
                    links=forged['instrumental_techniques']
                    if field=='remove':
                        links.pop()
                    elif field=='policy':
                        del binding['instrumental_evidence']['technique_policy_version']
                    elif field=='version':
                        forged['default_right_hand_plan']['technique_policy_version']=999
                    else:
                        old=links[0][field]
                        links[0][field]=('slide' if field=='kind' else True if field=='right_hand_reattack'
                                         else old+1 if isinstance(old,int) else old+'!')
                    for k in ('instrumental_techniques','default_right_hand_plan'):
                        protocol['fields'][k]=deepcopy(forged[k])
                    protocol['digest']=_performance_digest(binding,protocol['fields'])
                    with self.assertRaises(ValueError):
                        replay(forged)

    def test_repeat_signature_and_local_editor_selection(self):
        from test_guitar_performance_actions import fixture, choose_second
        p,g,bars=fixture()
        def same():
            return performance_measure_signature(p,bars[0])==performance_measure_signature(p,bars[1])
        self.assertTrue(same())
        g['instrumental_techniques'][1]['kind']='slide'
        self.assertFalse(same())
        g['instrumental_techniques'][1]['kind']='hammer_on'
        out=choose_second(p)['arrangements']['guitar']
        self.assertEqual(out['instrumental_techniques'],g['instrumental_techniques'][:1])
        self.assertEqual(len(technique_endpoint_note_ids(out)),2)
        self.assertTrue(validate_effective_bindings(out)['valid'])

    def test_rebuild_then_select_a_separate_or_shared_printed_measure(self):
        from printed_guitar_baseline import editor_project
        from test_guitar_performance_actions import fixture, choose_second, FRETS
        p,g,_=fixture()
        for h in g['readable_harmony']:
            h['key']=dict(tonic_pc=0)
        for printed in (1,2):
            rows=[]
            for i,origin in enumerate((0,1920),1):
                source=1 if i==1 else printed
                ns=[dict(source_id=n['id'],at=n['start_tick']%1920,length=120,string=n['string'],fret=n['fret'])
                    for n in g['notes'] if n['start_tick']//1920==source-1]
                grips=[dict(at=0,name='C',frets={str(s):f for s,f in FRETS.items()})]
                rows.append(dict(printed_measure=source,start=origin,end=origin+1920,capo=0,grips=grips,notes=ns))
            base=dict(measures=rows,song='演奏',default_pdf_sha256='pdf',prepared_sha256='p',route_sha256='r')
            edited=editor_project(Path('.'),base,prepared_project=p)
            before=edited['arrangements']['guitar']
            self.assertTrue(validate_effective_bindings(before)['valid'])
            self.assertEqual([t['measure'] for t in before['instrumental_techniques']],[1,2])
            self.assertEqual(len(technique_endpoint_note_ids(before)),4)
            after=choose_second(edited)['arrangements']['guitar']
            # The editor applies the choice to every visit of the same printed cell.
            self.assertEqual(after['instrumental_techniques'],before['instrumental_techniques'][:printed-1])
            self.assertTrue(validate_effective_bindings(after)['valid'])

    def test_adapter_refreshes_until_all_techniques_are_visible(self):
        from printing import input as adapter
        import json
        raw,_,_,bars,g,_=rendered()
        plan=dict(actual_measure_timeline=bars,blocks=[dict(canonical_first=1,length_bars=2,
                  occurrences=[dict(first=1)])])
        with TemporaryDirectory() as temp:
            source=Path(temp)/'source'
            out=Path(temp)/'out'
            (source/'guitar/rows').mkdir(parents=True)
            (out/'evidence').mkdir(parents=True)
            (source/'guitar/repeat_plan.json').write_text(json.dumps(plan),'utf8')
            (source/'project.json').write_text('{}','utf8')
            path=source/'guitar/rows/repeat_1.svg'
            ET.ElementTree(raw).write(path,encoding='utf-8')
            p=dict(arrangements=dict(guitar=g))
            with patch.object(adapter,'HTML',Path(temp)),patch.object(adapter.subprocess,'run') as draw:
                self.assertEqual(adapter.notation_source(source,out,p),(source,False))
                link=raw.find('.//*[@data-technique-id]')
                next(n for n in raw.iter() if link in list(n)).remove(link)
                ET.ElementTree(raw).write(path,encoding='utf-8')
                before=path.read_bytes()
                self.assertTrue(adapter.notation_source(source,out,p)[1])
                draw.assert_called_once()
                self.assertEqual(path.read_bytes(),before)


if __name__=='__main__':
    unittest.main()
