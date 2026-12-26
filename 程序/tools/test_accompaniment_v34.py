"""3.4 policy, onset ownership, chord clipping, and transposed motif round trips."""
from copy import deepcopy
import gzip
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from accompaniment_analysis import SongClock
from accompaniment_policy import KEY, MOTIF_FIELDS, validate_motifs, voice_for
from audit_piano_v2 import gate_errors
from guitar_harmony_coverage import assess
from instrumental_arrangement_v2 import _lead_rows, _nc, _voice_policy, _read_bound_evidence, rebuild_instrumentals_v2
from instrumental_source_melody import fingerprint
from instrumental_entry_gate import _reopen_verified_leads, lead_window
from instrumental_fingerstyle_v2 import plan_positions, add_texture
from instrumental_finalization_v2 import require_project_policy
from piano_v2_arrange import _lead_rows as piano_rows, _vocal_part, arrange_piano_v2
from piano_v2_delivery import physical
from piano_v2_form import plan_form
from piano_v2_source import _digest
from piano_v2_stage import _pack_source, unpack, verify_voice_snapshot
from piano_v2_voicing import melody_octaves
from test_instrumental_v2 import fixture, observed, span
from test_instrumental_v2_texture import chord
from test_piano_v2_arrange import fixture as piano_fixture, intro


def event(tick, pitch, *, turn=False, tier='low', offset=0., sid='intro1'):
    return dict(event_id=f'e{tick}', motif_id='ostinato', phrase_id='opening',
                motif_role='intra_beat_turn' if turn else 'primary_attack', register_tier=tier,
                section_id=sid, pitch_midi=pitch, start_seconds=tick/960+offset,
                end_seconds=(tick+220)/960, verified_attack=True, foreground=True)


def guitar_input(row):
    t = round(row['start_seconds']*960)
    return dict(observed(t,row['pitch_midi']), id='source_'+row['event_id'],
                polyphonic_event_id=row['event_id'], source_start_seconds=row['start_seconds'],
                source_end_seconds=row['end_seconds'], verified_attack=row['verified_attack'],
                **{k:row[k] for k in MOTIF_FIELDS})


def motif_rows():
    return [event(i*960+t,p,turn=turn,tier=tier) for i in range(4)
            for t,p,turn,tier in ((0,54,False,'low'),(240,58,True,'low'),
                                  (480,78,False,'high'),(720,86,True,'high'))]


def motif(rows):
    return dict(motif_id='ostinato', phrase_id='opening', section_id='intro1', start_tick=0, end_tick=3840,
                start_seconds=0.,end_seconds=4.,period_beats=2,cycle_count=4,events=deepcopy(rows))


def piano_source(rows):
    s = piano_fixture(n=2,bpm=120)
    intro(s).update(section_id='intro1',section_status='analyzed_active')
    s.polyphonic_ir.update(voice_policy_version='3.3', lead_voice=rows, motif_voices=[motif(rows)])
    s.binding.update(mode='test',voice_policy_version='3.3',accompaniment_policy_version='3.4',
                     motif_sha256=_digest([rows,s.motif_voices]))
    s.instrumental_arrangement_v2[KEY]='3.4'
    return s


class VersionTests(unittest.TestCase):
    def test_worker_does_not_silently_reuse_older_grouping_for_new_release(self):
        with patch.object(sys,'path',[str(Path(__file__).resolve().parents[1]/'desktop'),*sys.path]):
            from worker import saved_joint_decision
        from score_export import save_json
        request=dict(reuse_same_task_observations=True,accompaniment_policy_version='3.4')
        with TemporaryDirectory() as folder:
            root=Path(folder).resolve()
            path=root/'arrangement/first_source_meter/source_content/joint_rhythm/decision.json'
            for grouping, joint in ((3,5),(3,6),(4,5),(4,6)):
                save_json(path,dict(version=5,result=dict(policy=dict(grouping_version=grouping),
                                                          joint_rhythm=dict(policy=dict(version=joint)))))
                expected=path if (grouping,joint)==(4,6) else None
                self.assertEqual(saved_joint_decision(request,root),expected)
                self.assertEqual(saved_joint_decision(dict(request,accompaniment_policy_version='3.3'),root),path)
                self.assertEqual(saved_joint_decision(dict(request,first_source_decision=path),root),path)

    def bound_project(self):
        s=piano_source(motif_rows())
        doc=fixture(count=2)
        doc['shared_analysis']['input_binding']={}
        gate=dict(allowed_onset_intervals=[span(0,3840)],texture_onset_intervals=[span(0,3840)],texture_attacks=[],
                  ringout_intervals=[],rest_intervals=[],source_bindings={},digest='raw')
        ir=s.polyphonic_ir
        ir.update(source_backend='polyphonic_v3_ymt3',cache_sha256='a'*64,
                  inner_voices=[],bass_voice=[],artifacts=[],verified_lead_attacks=[])
        ir['sections'][0]['section_status']='analyzed_active'
        melody=dict(notes=[guitar_input(n) for n in ir['lead_voice']],polyphonic_ir=ir,verified_lead_attacks=[],
                    bindings=dict(cache=dict(cache_sha256=ir['cache_sha256'])))
        melody['digest']=fingerprint(melody)
        policy=_voice_policy(gate,pure=True,version='3.3',accompaniment_policy_version='3.4')
        evidence=dict(input_binding_digest=_digest({}),gate=gate,melody=melody,
                      digest=_digest([_digest({}),gate,melody,policy]),**policy)
        report=rebuild_instrumentals_v2(doc,source_dir=None,bound_evidence=evidence,accompaniment_policy_version='3.4')
        self.assertTrue(report['physical']['valid'])
        self.assertEqual(require_project_policy(doc,'3.4'),ir)
        return doc,s

    def test_bound_project_rejects_missing_lead_or_swapped_policy(self):
        doc,_=self.bound_project()
        with self.assertRaises(ValueError):
            require_project_policy(doc,'3.3')
        played=doc['arrangements']['guitar']['notes']
        played.remove(next(n for n in played if n.get('motif_id')))
        with self.assertRaisesRegex(ValueError,'舍弃原因'):
            require_project_policy(doc,'3.4')

    def test_release_format_roundtrip_including_piano_and_follow(self):
        # Synthetic file identities exercise the bundle readers without publishing any files.
        from instrumental_finalization_v2 import _bind_instrumental_evidence
        from score_follow_sources import _release
        import publish_new_song as publisher
        from returned_catalogue import V3_SUFFIXES, file_digest
        doc,s=self.bound_project()
        g=doc['arrangements']['guitar']
        replay=dict(sha256=_digest('seed'))
        _bind_instrumental_evidence(doc,replay)
        g['instrumental_voice_replay']=replay
        doc['accepted_vocal_project'].setdefault('events',[])
        s.accepted_vocal_project.update(deepcopy(doc['accepted_vocal_project']))
        s.actual_measure_timeline[:]=s.accepted_vocal_project['timing']['measure_timeline']
        hashes={k:_digest(k) for k in (*V3_SUFFIXES,'.musicxml','.mxl')}
        tracks={k:dict(name=k+'.mp3',sha256=hashes['original_audio' if k=='mix_audio' else k])
                for k in ('guitar_audio','mix_audio','vocals_audio','accompaniment_audio')}
        with TemporaryDirectory() as temp:
            base=Path(temp).resolve()
            for folder in ('score','prepared'):
                (base/folder/'guitar').mkdir(parents=True)
                publisher.save(base/folder/'project.json',doc)
                publisher.save(base/folder/'guitar/repeat_plan.json',dict(actual_measure_timeline=s.actual_measure_timeline))
            publisher.save(base/'prepared/verification.json',dict(passed=True,pages=1,paper_width_mm=210,
                                                                  layout_rows=[dict(source_measures=[1,2])]))
            publisher.save(base/'prepared/实印边界.json',dict(passed=True))
            s.binding.update(mode='single',frames=176400,full_recording=True,tracks=tracks,cache_sha256='a'*64,
                voice_sha256=_digest(s.accepted_vocal_project),timeline_sha256=_digest(s.actual_measure_timeline),
                source_sha256=file_digest(base/'score/project.json'),prepared_sha256=file_digest(base/'prepared/project.json'),
                route_sha256=file_digest(base/'prepared/guitar/repeat_plan.json'),pdf_sha256=hashes['guitar_pdf'],
                midi_sha256=hashes['guitar_midi'],harmony_digest=doc['harmony_v2']['digest'],
                evidence_digest=doc['instrumental_arrangement_v2']['evidence_digest'])
            arrangement=arrange_piano_v2(s).to_dict()
            digest=hashlib.sha256(json.dumps(arrangement,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
            (base/'piano.json.gz').write_bytes(_pack_source(s,arrangement,tracks,digest))
            task=base/'task'
            task.mkdir()
            target=task/'release_v33'
            stage=publisher.Stage(s.song,base,base/'score',target,dict(guitar=dict(pages=1)),{},doc,{})
            publisher.build_release(stage,base,hashes,target)
            files={role:dict(sha256=hashes[role]) for role in V3_SUFFIXES}
            self.assertEqual(_release(base,s.song,files),(target,s.binding))
            binding=publisher.read(target/'binding.json')
            self.assertEqual((binding[KEY],binding['voice_policy_version']),('3.4','3.3'))
            publisher.save(target/'binding.json',dict(binding, voice_policy_version='3.2'))
            with self.assertRaises(ValueError):
                publisher.validate_release_bundle(target,s.song,hashes)
            with self.assertRaises(ValueError):
                _release(base,s.song,files)
            publisher.save(target/'binding.json',dict(binding,voice_policy_version='3.2',accompaniment_policy_version='3.3'))
            with self.assertRaises(ValueError):
                _release(base,s.song,files)

    def test_pairing_and_legacy_replay(self):
        for version, voice in [('3.3','3.2'),('3.4','3.3')]:
            self.assertEqual(voice_for(version),voice)
            policy = _voice_policy({}, version=voice, accompaniment_policy_version=version)
            melody = dict(polyphonic_ir=dict(voice_policy_version=voice))
            evidence = dict(input_binding_digest='input',gate={},melody=melody,
                            digest=_digest(['input',{},melody,policy]),**policy)
            self.assertEqual(_read_bound_evidence(evidence,'input')[2],policy)
            other = '3.3' if version=='3.4' else '3.4'
            with self.assertRaises(ValueError):
                _read_bound_evidence(evidence,'input',accompaniment_policy_version=other)
            with self.assertRaises(ValueError):
                _voice_policy({},version=voice,accompaniment_policy_version=other)
        with self.assertRaises(ValueError):
            _voice_policy({},version='3.3')
        with self.assertRaises(ValueError):
            require_project_policy({},'3.4')

    def test_motif_reference_origin_and_timing(self):
        ir = piano_source(motif_rows()).polyphonic_ir
        self.assertEqual(len(validate_motifs(ir)),16)
        for name, value in [('verified_attack',False),('phrase_id','other'),('start_seconds',.04),('pitch_midi',61)]:
            with self.subTest(name=name),patch.dict(ir['lead_voice'][0],{name:value}),self.assertRaises(ValueError):
                validate_motifs(ir)
        with patch.dict(ir,dict(motif_voices=[])),self.assertRaises(ValueError):
            validate_motifs(ir)


class Gates(unittest.TestCase):
    def setUp(self):
        self.project = fixture(count=2)
        self.voice = self.project['accepted_vocal_project']
        self.clock = SongClock(self.voice)
        self.bars = self.voice['timing']['measure_timeline']
        self.section = dict(span(0,3840),kind='intro')

    def place(self, rows, gate, dropped=None):
        return _lead_rows([guitar_input(n) for n in rows],gate['allowed_onset_intervals'],
                          gate['rest_intervals'],[self.section],[],self.bars,self.clock,dropped,
                          gate.get('lead_opened_intervals',()))

    def test_four_ms_before_window_is_owned_by_one_verified_event(self):
        for turn in (False,True):
            n=event(480,65,turn=turn,offset=-.004)
            gate=dict(allowed_onset_intervals=[span(480,3840)],rest_intervals=[span(0,480)],
                      ringout_intervals=[])
            old=deepcopy(gate)
            reopened=_reopen_verified_leads(gate,self.voice,[n])
            self.assertEqual(gate,old)
            self.assertEqual(reopened['texture_onset_intervals'],old['allowed_onset_intervals'])
            note,=self.place([n],reopened)
            self.assertEqual(note['start_tick'],480)
            self.assertEqual(note['source_start_seconds'],n['start_seconds'])
            for changes in (dict(event_id='unrelated'),dict(verified_attack=False),dict(motif_id='other')):
                self.assertIsNone(lead_window(reopened['allowed_onset_intervals'],dict(n,**changes),n['start_seconds']))
            s=piano_source([n])
            s.gate.update(reopened)
            placed,=piano_rows(s,s.sections[0],s.chords,[])
            self.assertEqual((placed['on_tick'],placed['source_start_seconds']),(480,n['start_seconds']))

    def test_ringout_does_not_push_attack_to_previous_slot(self):
        gate=dict(allowed_onset_intervals=[span(0,478),span(605,3840)],ringout_intervals=[span(478,605)],
                  rest_intervals=[])
        n=event(480,67,offset=-.004)
        initial=deepcopy(gate)
        reopened=_reopen_verified_leads(gate,self.voice,[n])
        self.assertEqual(gate,initial)
        self.assertEqual(self.place([n],reopened)[0]['start_tick'],480)
        self.assertEqual(reopened['texture_onset_intervals'],initial['allowed_onset_intervals'])
        self.assertFalse(any(x['start_tick']<=480<x['end_tick'] for x in reopened['ringout_intervals']))
        self.assertTrue(any(x['start_tick']<=481<x['end_tick'] for x in reopened['ringout_intervals']))
        self.assertEqual(_reopen_verified_leads(gate,self.voice,[dict(n,verified_attack=False)]),gate)
        s=piano_source([n])
        s.gate.update(reopened)
        a=arrange_piano_v2(s)
        hits=[(m['voice_role'],m['on_tick']) for m in a.notes if 478<=m['on_tick']<605]
        self.assertEqual(hits,[('melody',480)])
        self.assertEqual(physical(s,a)['gate_errors'],0)
        bad=deepcopy(a.notes)
        next(m for m in bad if m['voice_role']=='melody')['motif_id']='wrong'
        self.assertIn('motif_source',gate_errors(s,[dict(n,sound_end_tick=n['key_up_tick']) for n in bad])[0]['reasons'])

    def test_rest_and_insufficient_room_never_open(self):
        n=event(480,57)
        gate=dict(allowed_onset_intervals=[span(0,470),span(600,3840)],
                  ringout_intervals=[],rest_intervals=[span(470,600)])
        result=_reopen_verified_leads(gate,self.voice,[n])
        self.assertFalse(result.get('lead_opened_intervals'))
        self.assertFalse(self.place([n],result))
        self.assertEqual(gate['rest_intervals'],result['rest_intervals'])

    def test_rounded_start_edge_does_not_advance_or_delay_the_motif(self):
        edge=dict(span(484,1920),start_seconds=self.clock.seconds(480)+.004)
        gate=dict(allowed_onset_intervals=[edge],rest_intervals=[],ringout_intervals=[])
        n=event(480,62)
        result=_reopen_verified_leads(gate,self.voice,[n])
        self.assertEqual(self.place([n],result)[0]['start_tick'],480)
        self.assertEqual(result['texture_onset_intervals'],[edge])
        self.assertFalse(lead_window(result['allowed_onset_intervals'],dict(n,verified_attack=False),n['start_seconds']))

    def test_strong_turn_cannot_replace_main_in_same_slot(self):
        primary=event(480,67)
        turn=event(496,68,turn=True)
        notes=[guitar_input(primary),guitar_input(turn)]
        notes[1]['voice_weight']=1.
        notes[0]['voice_weight']=.1
        chosen,=_lead_rows(notes,[self.section],[],[self.section],[],self.bars,self.clock)
        self.assertEqual(chosen['motif_role'],'primary_attack')
        s=piano_source([turn,primary])
        turn['melody_accent']=True
        selected,=piano_rows(s,s.sections[0],s.chords,[])
        self.assertEqual(selected['source_id'],primary['event_id'])

    def test_trim_only_empty_clipped_fragments(self):
        for duration,modern,played,keep in ((20,False,False,True),(20,True,False,False),
                                          (119,True,False,False),(120,True,False,True),(20,True,True,True)):
            with self.subTest(duration=duration,modern=modern,played=played):
                p=deepcopy(self.project)
                g=p['arrangements']['guitar']
                p['shared_analysis']['harmony']=deepcopy(g['readable_harmony'])
                stop=self.bars[0]['end_tick']
                if played:
                    g['notes']=[dict(start_tick=stop-duration,end_tick=stop)]
                g['notes'].extend(dict(id=str(pitch), start_tick=stop, end_tick=stop+480,
                                       pitch_midi=pitch,stable_vocal_pattern_id='held')
                                  for pitch in (60,64))
                before=deepcopy(p['harmony_v2']['measures'][0]['events'])
                with patch('instrumental_arrangement_v2.compute_capo_suggestions',return_value=[]):
                    backup=_nc(p,[span(0,stop-duration)],self.clock,trim_fragments=modern)
                self.assertEqual(backup['0']['events'],before)
                self.assertEqual(bool(p['harmony_v2']['measures'][0]['events']),keep)
                self.assertEqual(g['readable_harmony'][0]['end_tick'],stop-duration if keep else stop)
                self.assertEqual(g['readable_harmony'][1]['id'],'c0' if keep else 'c1')
                coverage=assess(p)
                self.assertTrue(coverage['passed'])
                self.assertEqual((coverage['checked_windows'],coverage['missing_windows']),(1,0))


class InstrumentTests(unittest.TestCase):
    def test_shape_and_register_consistency_avoids_filler_collisions(self):
        project=fixture(count=2)
        g=project['arrangements']['guitar']
        voice=project['accepted_vocal_project']
        clock=SongClock(voice)
        bars=voice['timing']['measure_timeline']
        section=dict(span(0,3840),kind='intro',section_status='analyzed_active')
        events=motif_rows()
        leads=_lead_rows([guitar_input(n) for n in events],[section],[],[section],[],bars,clock)
        positions=plan_positions(g,clock,[],leads,bars,voice_policy_version='3.3')
        for index in range(4):
            self.assertEqual(len({(n['pitch_midi'],n['string'],n['fret']) for n in leads[index::4]}),1)
        self.assertGreaterEqual(leads[2]['pitch_midi']-leads[0]['pitch_midi'],7)
        self.assertTrue(all(n['phrase_id']=='opening' for n in leads))
        context=dict(ir=dict(sections=[section],motif_voices=[motif(events)]),
                     gate=dict(texture_onset_intervals=[section]),pure=[],changes={})
        notes=add_texture(g,bars,leads,[],[section],[chord(0,3840)],positions,clock,{},
                          activity=[section],enhancement=context)
        self.assertEqual(len([n for n in notes if n.get('motif_id')]),len(events))
        self.assertFalse(any(n['role']=='harmony' for n in notes))
        for n in notes:
            self.assertTrue(0<=n['fret']<=12)
            self.assertFalse(any(other is not n and other['string']==n['string']
                             and n['start_tick']<other['end_tick'] and other['start_tick']<n['end_tick'] for other in notes))

    def test_piano_repeats_before_a_new_phrase_use_the_same_octaves(self):
        s=piano_source(motif_rows())
        rows=piano_rows(s,s.sections[0],s.chords,[])
        self.assertEqual(len(rows),16)
        choices=melody_octaves(rows,s.clock,voice_policy_version='3.3')
        self.assertEqual(choices[:4]*4,choices)
        self.assertGreaterEqual(choices[2]-choices[0],7)
        for pitch in (44,91):
            following=dict(phrase_id='free',on_tick=3840,source_pitch_midi=pitch)
            result=melody_octaves(rows+[following],s.clock,voice_policy_version='3.3')
            self.assertEqual(result[:-1],choices)
        a=arrange_piano_v2(s)
        self.assertEqual(physical(s,a)['errors'],0)
        self.assertEqual([n['pitch_midi'] for n in a.notes if n.get('motif_id')],choices)

    def test_snapshot_roundtrip_and_rejection_of_stale_motif(self):
        s=piano_source(motif_rows())
        a=arrange_piano_v2(s).to_dict()
        encoded=json.dumps(a,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()
        packet=_pack_source(s,a,{},hashlib.sha256(encoded).hexdigest())
        with TemporaryDirectory() as folder:
            path=Path(folder)/'snapshot.gz'
            path.write_bytes(packet)
            copy,arr=unpack(path)
            self.assertEqual(copy.motif_voices,s.motif_voices)
            self.assertEqual(arr.notes,a['notes'])
            payload=json.loads(gzip.decompress(packet))
            payload['polyphonic_ir']['motif_voices'][0]['events'][0]['phrase_id']='different'
            path.write_bytes(gzip.compress(json.dumps(payload).encode()))
            with self.assertRaises(ValueError):
                unpack(path)
        bad=deepcopy(a)
        next(n for n in bad['notes'] if n.get('motif_id'))['register_tier']='changed'
        with self.assertRaises(ValueError):
            verify_voice_snapshot(s.binding,s.polyphonic_ir,bad)
        missing=deepcopy(a)
        missing['notes'].remove(next(n for n in missing['notes'] if n.get('motif_id')))
        with self.assertRaisesRegex(ValueError,'遗漏'):
            verify_voice_snapshot(s.binding,s.polyphonic_ir,missing)

    def test_pickup_does_not_shift_the_four_bar_piano_accent(self):
        from piano_v2_voicing import bass_line, voice_leading
        s=piano_fixture(n=2, bpm=70,progression=[(0,1920,0,'7',0)])
        s.binding[KEY]='3.4'
        s.actual_measure_timeline[0]['pickup']=True
        plan=plan_form(s)
        bars=plan['bar_assignments']
        bars[0]['vocal_ticks']=0
        bars[1].update(pattern_id='P4_CHORUS_DRIVE',thin=False)
        bass=bass_line(s.chords)
        shapes=voice_leading(s.chords,bars,[])
        def count():
            rows=_vocal_part(s,plan,bass,shapes,[])
            self.assertTrue(all(n['measure']==2 for n in rows))
            return sum(n['hand']=='right' and n['on_tick']==1920 for n in rows)
        self.assertEqual(count(),4)
        s.binding[KEY]='3.3'
        self.assertEqual(count(),3)

    def test_extrapolated_ending_never_adds_a_vocal_phrase(self):
        s=piano_source(motif_rows())
        s.actual_measure_timeline[-1]['boundary_basis']='extrapolated_release'
        s.sections[0]['end_tick']-=360
        self.assertEqual(plan_form(s)['bar_assignments'][-1]['vocal_ticks'],0)
        s.binding[KEY]='3.3'
        self.assertEqual(plan_form(s)['bar_assignments'][-1]['vocal_ticks'],360)

