import unittest
from unittest.mock import patch

from guitar_phrase_voicing import arrange_phrase_guitar, coincident_fillings, vocal_capo_order


def profiles(*capos):
    return [dict(capo=c,wide=i*2,difficulty=i*1000,sung_ticks=2000) for i,c in enumerate(capos)]


class VocalCapoTests(unittest.TestCase):
    def test_local_omission_requires_generated_filling_bass_and_melody(self):
        shared = {'statistics': {'bar_ticks': 480}, 'sections': [{'kind':'interlude','start_tick':0,'end_tick':960}]}
        base = dict(start_tick=480, end_tick=600, role='harmony', generated_companion_chord_pitch_classes=[4,8,11])
        notes = [dict(base,id='filling'), dict(base,id='manual'), dict(base,id='claimed',source_voice_id='recording'),
                 dict(base,id='alone',start_tick=510), dict(base,id='bass',role='bass'),
                 dict(base,id='lead',role='instrumental_melody',source_melody_id='lead_source',start_tick=400)]
        guitar = dict(notes=notes, manual_locked_note_ids=['manual'])
        self.assertEqual([n['id'] for n in coincident_fillings(shared,guitar,600)], ['filling'])
        shared['sections'][0]['kind']='vocal'
        self.assertEqual(coincident_fillings(shared,guitar,600), [])

    def test_one_local_filling_before_changing_the_whole_capo(self):
        change = dict(failure_tick=880, note_id='chord_fill', action='omit')
        def attempt(shared,vocal,capo,*args,**kwargs):
            self.assertEqual(capo,2)
            if kwargs.get('local_filling') == [change]:
                return {'configuration':{'capo_fret':capo}}
            error=ValueError('器乐十二品内未找到可行路径')
            error.register_failure_tick=880
            error.local_fillings=[change]
            raise error
        with patch('guitar_phrase_voicing.vocal_capo_profiles',return_value=profiles(2,0,1,3,4)), \
             patch('guitar_phrase_voicing._arrange_phrase_guitar',side_effect=attempt):
            result=arrange_phrase_guitar({}, {}, provisional_vocal=True, voice_context={})
            self.assertEqual(result['configuration']['capo_fret'],2)
            self.assertEqual(result['initial_joint_feasibility']['failed_attempts'][0]['failed_tick_at_maximum_fret'],880)

    def test_sung_e_major_favours_d_or_e_shapes_over_eflat(self):
        roots = [4, 9, 11, 6, 1]
        harmony = [dict(name='chord', root_pc=root, bass_pc=root, quality='m7' if i >= 3 else '',
                        start_tick=i*480, end_tick=(i+1)*480) for i,root in enumerate(roots)]
        shared = dict(harmony=harmony, sections=[dict(kind='vocal', start_tick=0, end_tick=2400)])
        order = vocal_capo_order(shared)
        self.assertLess(order.index(2),order.index(1))
        self.assertLess(order.index(0),order.index(1))
        shared['sections'][0]['kind'] = 'intro'
        self.assertEqual(vocal_capo_order(shared),[])

    def test_instrumental_conflict_tries_easier_sung_shapes_next(self):
        attempts=[]
        def attempt(shared,vocal,capo,*args,**kwargs):
            attempts.append(capo)
            if capo==2:
                raise ValueError('器乐十二品内未找到可行路径')
            return {'configuration':{'capo_fret':capo}}
        with patch('guitar_phrase_voicing.vocal_capo_profiles',return_value=profiles(2,0,4,1,3)), \
             patch('guitar_phrase_voicing._arrange_phrase_guitar',side_effect=attempt):
            result = arrange_phrase_guitar({}, {}, provisional_vocal=True, voice_context={})
            self.assertEqual(result['configuration']['capo_fret'],0)
            self.assertEqual(attempts,[2,0])
            attempts.clear()
            with self.assertRaises(ValueError):
                arrange_phrase_guitar({}, {}, capo=2, provisional_vocal=True, voice_context={})
            self.assertEqual(attempts,[2])

    def test_five_edits_are_whole_song_limit_and_next_capo_starts_clean(self):
        from guitar_local_filling import choose_capo
        for required in (0, 1, 5, 6):
            tried=[]
            def arrange(shared,vocal,capo,*args,local_filling=None,**kwargs):
                edits=local_filling or []
                tried.append((capo,len(edits)))
                if capo==0 or len(edits)==required:
                    return {'configuration':{'capo_fret':capo}}
                idx=len(edits)
                error=ValueError('器乐十二品内未找到可行路径')
                error.register_failure_tick=9600*idx
                error.local_fillings=[{'action':'release' if idx%2 else 'omit','end_tick':9600*idx,
                                       'failure_tick':9600*idx,'note_id':f'event_{idx}'}]
                raise error
            selected=choose_capo({}, {}, None,None,{}, profiles(2,0),arrange)['initial_joint_feasibility']
            self.assertEqual(max(count for _,count in tried),min(required,5))
            self.assertEqual(selected['selected_initial_capo'],2 if required<=5 else 0)
            self.assertEqual(len(selected['applied_edits']),required if required<=5 else 0)
            self.assertEqual(selected['review_capos'],[2] if required==6 else [])
            if required==6:
                self.assertEqual(tried[-1],(0,0))
                with self.assertRaisesRegex(ValueError,'5'):
                    choose_capo({}, {}, 2,None,{}, profiles(2,0),arrange)

    def test_similar_capo_preserves_all_notes_before_any_reduction(self):
        from guitar_local_filling import choose_capo
        rows=profiles(2,0)
        rows[1].update(wide=1,difficulty=40)
        def arrange(shared,vocal,capo,*args,**kwargs):
            self.assertIsNone(kwargs['local_filling'])
            if capo==0:return {'configuration':{'capo_fret':0}}
            error=ValueError('器乐十二品内未找到可行路径')
            error.local_fillings=[dict(action='omit',note_id='a',failure_tick=480)]
            raise error
        result=choose_capo({}, {}, None,None,{}, rows,arrange)
        self.assertEqual(result['configuration']['capo_fret'],0)

    def test_release_before_omission_and_protect_chord_quality_and_locks(self):
        from guitar_local_filling import candidates, apply_edits
        from copy import deepcopy
        shared={'harmony':[dict(id='d',root_pc=2,pitch_classes=[2,6,9])],
                'sections':[dict(kind='intro',start_tick=0,end_tick=960)],'statistics':{'bar_ticks':480}}
        def note(identity,role,pitch,start,end,**kw):
            return dict(id=identity,role=role,pitch_midi=pitch,start_tick=start,end_tick=end,chord_id='d',**kw)
        parts=dict(generated_companion_chord_pitch_classes=[2,6,9])
        notes=[note('bass','bass',50,0,480),note('melody','instrumental_melody',62,0,240,source_melody_id='m1'),
               note('next','instrumental_melody',64,240,480,source_melody_id='m2'),
               note('third','harmony',54,0,480,**parts),note('fifth','harmony',57,0,480,**parts),
               note('manual','harmony',57,0,480,**parts)]
        g=dict(notes=notes,manual_locked_note_ids=['manual'])
        edits=candidates(shared,g,240)
        self.assertEqual(edits[0]['action'],'release')
        self.assertEqual([e['note_id'] for e in edits if e['action']=='omit'],['fifth'])
        self.assertFalse(any(e['note_id'] in ('bass','melody','next','manual') for e in edits))
        shortening,omission=edits[0],edits[-1]
        trial=deepcopy(g);apply_edits(shared,trial,[shortening])
        shortened=next(n for n in trial['notes'] if n['id']==shortening['note_id'])
        self.assertEqual((shortened['start_tick'],shortened['end_tick']),(0,240))
        with self.assertRaises(ValueError):apply_edits(shared,deepcopy(g),[omission]*6)
        with self.assertRaises(ValueError):apply_edits(shared,deepcopy(g),[omission,omission])
        shared['harmony'][0]['pitch_classes']=[2,9]
        self.assertFalse(any(e['action']=='omit' and e['note_id']=='fifth' for e in candidates(shared,g,240)))

    def test_over_limit_draft_is_available_without_publishing_it(self):
        import json
        from pathlib import Path
        import sys
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        with patch.object(sys,'path',[str(Path(__file__).resolve().parents[1]/'desktop'),*sys.path]):
            import worker
        with TemporaryDirectory() as temp:
            folder=Path(temp)
            inputs={}
            for key in ('audio','lyrics'):
                file=folder/key
                file.write_text(key)
                inputs.update({key:str(file),key+'_sha256':worker.sha(file)})
            task=dict(inputs=inputs)
            project=folder/'project.json'
            issue=dict(stage='guitar_capo_choice',message='请决定采用备选夹位。')
            project.write_text(json.dumps({'automatic_draft':{'issues':[issue]}}))
            op=SimpleNamespace(result={},request={'auto_export':True})
            with patch.object(worker,'publish_song_files',return_value=folder), patch.object(worker,'versions',return_value=[]), \
                 patch.object(worker,'remember_version') as register, patch.object(worker,'export') as export:
                with self.assertRaisesRegex(worker.ReviewNeeded,'备选夹位'):
                    worker.complete_generation(op,folder/'task.json',task,project)
                register.assert_not_called()
                export.assert_not_called()
            self.assertEqual(task['music_review'],'guitar_capo_choice')
            self.assertEqual(op.result['project_path'],str(project))

    def test_repeated_passages_each_consume_one_note_in_the_saved_recipe(self):
        from copy import deepcopy
        from guitar_local_filling import candidates, apply_edits
        shared={'sections':[], 'harmony':[], 'statistics':{'bar_ticks':1440}}
        notes=[]
        for i in range(6):
            tick=i*2880
            section=('intro','interlude','outro')[i//2]
            shared['sections'].append(dict(kind=section,start_tick=tick,end_tick=tick+1440))
            shared['harmony'].append(dict(id=str(i),root_pc=4,bass_pc=4,pitch_classes=[4,8,11]))
            for role,pitch in [('bass',52),('instrumental_melody',68),('harmony',59)]:
                n=dict(id=f'{role}{i}', role=role,pitch_midi=pitch,start_tick=tick,end_tick=tick+240,chord_id=str(i))
                if role=='instrumental_melody':n['source_melody_id']=f'source{i}'
                if role=='harmony':n['generated_companion_chord_pitch_classes']=[4,8,11]
                notes.append(n)
        g={'notes':notes}
        edits=[candidates(shared,g,i*2880+120)[0] for i in range(6)]
        original=deepcopy(g)
        with self.assertRaises(ValueError):apply_edits(shared,g,edits)
        self.assertEqual(g,original)
        apply_edits(shared,g,edits[:5])
        self.assertEqual([n for n in notes if n['role']!='harmony'],
                         [n for n in original['notes'] if n['role']!='harmony'])
        self.assertEqual([n['id'] for n in g['notes'] if n['role']=='harmony'],['harmony5'])
        self.assertEqual(len(g['local_filling_edits']),5)
        with self.assertRaises(ValueError):apply_edits(shared,g,edits[5:])
        self.assertEqual(len(g['local_filling_edits']),5)

    def test_older_reference_reconciliation_also_stops_at_five(self):
        from guitar_initial_feasibility import reconcile_unisons
        from guitar_local_filling import CapoChoiceNeeded
        notes=[]
        for i in range(6):
            note=dict(start_tick=i*480,end_tick=i*480+240,pitch_midi=59,section='intro')
            notes.extend([dict(note,id=f'lead{i}',role='instrumental_melody',source_request_pitch_midi=59),
                          dict(note,id=f'fill{i}',role='harmony')])
        guitar=dict(notes=notes,configuration={'capo_fret':2})
        with patch('guitar_instrumental_register.editable_notes',return_value={n['id'] for n in notes}), \
             patch('instrumental_phrase_register.event_possible',side_effect=lambda active,*args:len(active)<2):
            with self.assertRaises(CapoChoiceNeeded) as failure:
                reconcile_unisons({},guitar)
        self.assertEqual(len(failure.exception.attempts[0]['edits']),5)
        self.assertEqual(len(guitar['notes']),12)
