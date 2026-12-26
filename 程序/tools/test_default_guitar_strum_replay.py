"""端到端验证默认右手、印谱拍轴、钢琴快照与离线协议。"""
from contextlib import ExitStack
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import accompaniment_policy as policy
from default_guitar_patterns import CONFIG
from harmony_v2_guitar import _digest
import instrumental_finalization_v2 as final
from instrumental_rhythm_v2 import prepare_default_instrumentals
from piano_v2_source import ROOT, RECEIVED
import publish_new_song as publisher
from score_export import key_definition
from tempo_display import reference_quarter_tempo
from test_harmony_v2_round1 import window
from test_harmony_v2_round3 import fixture, note
from test_vocal_guitar_strum_evidence import cache_fixture

with patch.object(sys,'path',[str(ROOT/'程序/HTML/scripts'),*sys.path]):
    import prepare_print_source as printing


def generate(root,version='3.5',intro=False):
    p = fixture(4)
    voice = p['accepted_vocal_project']
    voice['notation'].update(key=key_definition('C'), jianpu_reference_midi=60)
    voice.update(title='合成回放', lyric_mapping=dict(mapped_characters=0, character_count=0),
                 tempo_events=[dict(tick=0, bpm=reference_quarter_tempo(voice))])
    voice['events'] = [dict(id=f"rest-{b['number']}", measure=b['number'], start_tick=b['start_tick'],
                            end_tick=b['end_tick'], pitch_midi=None, type='whole', dots=0, grace=False, kind='rest',
                            duration_ticks=b['end_tick']-b['start_tick'], ties=[])
                       for b in voice['timing']['measure_timeline']]
    sources,cache = cache_fixture(root)
    if policy.uses_shared_plan(version or policy.CURRENT):
        # 无人声的合成样本也要绑定人声输入。专门提供了人声的用例保留其原轨。
        sources.setdefault('vocals',dict(sources['other']))
    p['shared_analysis'].update(input_binding=dict(sources=sources),
        harmony_windows=[dict(window(i*1920,(i+1)*1920),harmonic_rms=.1) for i in range(4)])
    if intro:
        p['shared_analysis']['sections'] = [
            dict(kind='intro',start_tick=0,end_tick=1920,start_seconds=0.,end_seconds=2.),
            dict(kind='vocal',start_tick=1920,end_tick=7680,start_seconds=2.,end_seconds=8.)]
    g = p['arrangements']['guitar']
    g.update(notes=[note(str(i),5,3,start=i*1920,end=i*1920+120,section='vocal') for i in range(4)],
             instrument='guitar',attack_events=[],hand_positions=[])
    g['configuration']['maximum_fret'] = 20
    final.finish_generated_guitar(p,root,root/'可编辑工程',accompaniment_policy_version=version)
    return json.loads(json.dumps(p)),sha256(cache.read_bytes()).hexdigest()


def replay(p):
    return final.replay_final_project(p['shared_analysis'],p['accepted_vocal_project'],p['arrangements']['guitar'])


def rebar(p):
    # 将开头的 4/4 + 4/4 改为 3/4 + 3/4 + 2/4。原曲拍点和总时长不变。
    v = p['accepted_vocal_project']
    bars = v['timing']['measure_timeline']
    bars[0].update(end_tick=1440,end_seconds=1.5,meter=[3,4])
    bars[1].update(start_tick=1440,start_seconds=1.5,end_tick=2880,end_seconds=3.,meter=[3,4])
    bars.insert(2,dict(bars[1],start_tick=2880,start_seconds=3.,end_tick=3840,end_seconds=4.,meter=[2,4]))
    for i,b in enumerate(bars,1):
        b['number'] = i
    v['statistics']['measure_count'] = len(bars)
    return True


class Replay(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ,SMG_YOURMT3_CACHE_DIR=str(self.root),
                                     SMG_YOURMT3_EXPECTED='',SMG_YOURMT3_POLICY='required'))

    def test_policy_queries(self):
        for version,voice,right in [('3.3','3.2','v2.0'),('3.4','3.3','v2.0'),('3.5','3.3','v2.1'),
                                    ('3.6','3.3','v2.2'),('3.7','3.3','v2.3'),('3.8','3.3','v2.4'),
                                    ('3.9','3.3','v2.5'),('3.10','3.3','v2.6')]:
            self.assertTrue(policy.supported(version))
            self.assertEqual(policy.voice_for(version),voice)
            self.assertEqual(policy.right_hand_for(version),right)
            self.assertEqual(policy.uses_motifs(version),version!='3.3')
            self.assertEqual(policy.uses_nc_fragment_trim(version),version!='3.3')
            self.assertEqual(policy.uses_vocal_strum(version),version in ('3.5','3.6','3.7','3.8','3.9','3.10'))
        for f in (policy.supported,policy.voice_for,policy.right_hand_for,policy.uses_vocal_strum,
                  policy.uses_motifs,policy.uses_nc_fragment_trim):
            for v in (None,'4.0',[],3.5):
                with self.assertRaises(ValueError):
                    f(v)

    def test_offline_vocal_only_and_mixed(self):
        for intro in (False,True):
            with TemporaryDirectory() as folder,patch.dict(os.environ,SMG_YOURMT3_CACHE_DIR=folder):
                p,digest = generate(Path(folder),intro=intro)
            ir = final.require_project_policy(p,'3.5')
            self.assertEqual(bool(ir['sections']),intro)
            self.assertEqual(ir['cache_sha256'],digest)
            g = p['arrangements']['guitar']
            b = g['instrumental_voice_replay']
            self.assertNotIn('vocal_strum_evidence',b['instrumental_evidence'])
            self.assertEqual(b['vocal_strum_evidence']['cache_sha256'],digest)
            protocol = b['performance_protocol']
            self.assertEqual((protocol['version'],protocol[policy.KEY]),(2,'3.5'))
            self.assertEqual(protocol['strum_evidence_digest'],b['vocal_strum_evidence']['digest'])
            self.assertEqual(protocol['default_right_hand_policy_version'],'v2.1')
            if not intro:
                self.assertEqual(g['default_right_hand_plan']['strum_bar_count'],4)
            with ExitStack() as stack:
                for name in ('socket.socket.connect','urllib.request.urlopen','soundfile.SoundFile',
                             'polyphonic_ir_v3.load_ymt3_cache','voice_decomposition_v3.load_ymt3_cache',
                             'instrumental_arrangement_v2.build_entry_gate','vocal_guitar_strum_evidence.extract_evidence'):
                    stack.enter_context(patch(name,side_effect=AssertionError(name)))
                rebuilt,valid = replay(p)
                self.assertTrue(valid['instrumental_arrangement_replayed'])
                self.assertEqual(rebuilt['arrangements']['guitar']['default_pattern_actions'],g['default_pattern_actions'])
            with self.assertRaises(ValueError):
                prepare_default_instrumentals(p,source_dir=None,offline_replay=True,
                                              bound_evidence=b['instrumental_evidence'])

    def test_empty_piano_voice_and_snapshot(self):
        self.check_snapshot('3.5')

    def check_snapshot(self,version):
        import piano_v2_source as piano
        from piano_v2_arrange import arrange_piano_v2
        from piano_v2_stage import _pack_source,unpack
        from accompaniment_export import write_midi
        from score_audio_delivery import delivery_parts
        from returned_catalogue import file_digest, V3_SUFFIXES
        from score_follow_sources import _release
        p,_ = generate(self.root,version)
        track,voice,bars = delivery_parts(p)
        midi = self.root/'test.mid'
        write_midi(midi,track,voice)
        # 暂存和跟谱使用真实工程、MIDI、钢琴快照。其余成品只构造测试摘要。
        hashes = {k:_digest(k) for k in (*V3_SUFFIXES,'.musicxml','.mxl')}
        hashes['guitar_midi'] = file_digest(midi)
        tracks = {k:dict(name=k+'.mp3',sha256=hashes['original_audio' if k=='mix_audio' else k])
                  for k in ('guitar_audio','mix_audio','vocals_audio','accompaniment_audio')}
        for folder in ('score','prepared'):
            (self.root/folder/'guitar').mkdir(parents=True)
            publisher.save(self.root/folder/'project.json',p)
            publisher.save(self.root/folder/'guitar/repeat_plan.json',dict(actual_measure_timeline=bars))
        publisher.save(self.root/'prepared/verification.json',dict(passed=True,pages=1,paper_width_mm=210,
                       layout_rows=[dict(source_measures=[1,2,3,4])]))
        publisher.save(self.root/'prepared/实印边界.json',dict(passed=True))
        binding = dict(mode='single',frames=352800,full_recording=True,recording_rests=[],tracks=tracks,
                       source_sha256=file_digest(self.root/'score/project.json'),
                       prepared_sha256=file_digest(self.root/'prepared/project.json'),
                       route_sha256=file_digest(self.root/'prepared/guitar/repeat_plan.json'),
                       pdf_sha256=hashes['guitar_pdf'],midi_sha256=hashes['guitar_midi'])
        source = piano._source('example',deepcopy(p),bars,binding,midi.read_bytes())
        self.assertEqual(source.sections,[])
        self.assertEqual(source.midi['max_error_ms'],0.)
        arrangement = arrange_piano_v2(source).to_dict()
        digest = sha256(json.dumps(arrangement,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        path = self.root/'piano.json.gz'
        path.write_bytes(_pack_source(source,arrangement,tracks,digest))
        result,_ = unpack(path)
        self.assertEqual(result.motif_voices,[])
        self.assertEqual(result.binding[policy.KEY],version)
        target = self.root/'task/release_v33'
        target.parent.mkdir()
        stage = publisher.Stage(source.song,self.root,self.root/'score',target,dict(guitar=dict(pages=1)),{},p,{})
        publisher.build_release(stage,self.root,hashes,target)
        files = {role:dict(sha256=hashes[role]) for role in V3_SUFFIXES}
        self.assertEqual(_release(self.root,source.song,files),(target,binding))
        bundle = publisher.read(target/'binding.json')
        publisher.save(target/'binding.json',dict(bundle,protocol='f'*64))
        with self.assertRaises(ValueError):
            _release(self.root,source.song,files)

    def test_protocol_and_source_tampering(self):
        original,_ = generate(self.root)
        for case in ('delete','payload','source','cache','policy','protocol','saved','actual','config','version','legacy'):
            p = deepcopy(original)
            g = p['arrangements']['guitar']
            b = g['instrumental_voice_replay']
            e,proto = b['vocal_strum_evidence'],b['performance_protocol']
            if case=='delete':
                del b['vocal_strum_evidence']
            elif case=='payload':
                e['events'] = ''
            elif case in ('source','cache'):
                if case=='source':
                    e['source_bindings']['other']['offset_seconds'] += .125
                else:
                    e['cache_sha256'] = 'f'*64
                e['digest'] = _digest({k:v for k,v in e.items() if k!='digest'})
                g['default_right_hand_plan']['strum_evidence_digest'] = e['digest']
                final._bind_performance(g,b)
            elif case=='policy':
                b['instrumental_evidence'][policy.KEY] = '3.4'
            elif case=='protocol':
                proto['version'] = 1
            elif case=='saved':
                proto['fields']['default_right_hand_plan']['bpm'] += 1
            elif case=='actual':
                g['default_right_hand_plan']['bpm'] += 1
            elif case=='config':
                g['default_right_hand_plan']['recognition_config_digest'] = 'e'*64
                final._bind_performance(g,b)
            elif case=='version':
                proto[policy.KEY] = '3.4'
            else:
                del b['performance_protocol']
            for check in (lambda:final.require_project_policy(p,'3.5'),lambda:final.require_project_policy(p,'3.4'),
                          lambda:replay(p)):
                with self.subTest(case=case),self.assertRaises(ValueError):
                    check()

    def test_relabel_all_as_legacy(self):
        p,_ = generate(self.root)
        g = p['arrangements']['guitar']
        b = g['instrumental_voice_replay']
        report = p['instrumental_arrangement_v2']
        for obj in (report,report['replay']['evidence'],g['instrumental_arrangement_v2'],b['instrumental_evidence']):
            obj[policy.KEY]='3.4'
        del b['vocal_strum_evidence']
        final._bind_performance(g,b)
        with self.assertRaises(ValueError):
            final.require_project_policy(p,'3.4')
        with self.assertRaises(ValueError):
            replay(p)

    def test_legacy_formula_and_exact_replay(self):
        for version in ('3.3','3.4'):
            p,_ = generate(self.root,version,intro=True)
            g = p['arrangements']['guitar']
            b = g['instrumental_voice_replay']
            proto = b['performance_protocol']
            self.assertEqual(proto['version'],1)
            self.assertEqual(proto['digest'],_digest([1,b['sha256'],b.get('route_sha256'),
                                                     b['instrumental_evidence']['digest'],proto['fields']]))
            self.assertNotIn('vocal_strum_evidence',b)
            self.assertEqual(g['default_right_hand_policy_version'],'v2.0')
            with patch('vocal_guitar_strum_evidence.extract_evidence',side_effect=AssertionError):
                rebuilt,_ = replay(p)
            self.assertEqual(final._performance_data(g),final._performance_data(rebuilt['arrangements']['guitar']))
            for key,value in [('version',2),('fields',{})]:
                with patch.dict(proto,{key:value}),self.assertRaises(ValueError):
                    final.require_project_policy(p,version)

    def test_print_reprojects_on_original_song_clock(self):
        p,_ = generate(self.root)
        path = self.root/'project.json'
        raw = json.dumps(p).encode()
        path.write_bytes(raw)
        previous = deepcopy(p['accepted_vocal_project']['timing'])
        before = p['arrangements']['guitar']['instrumental_voice_replay']['vocal_strum_evidence']
        rebar(p)
        with (patch('vocal_guitar_strum_evidence.extract_evidence',side_effect=AssertionError),
              patch('instrumental_arrangement_v2.build_entry_gate',side_effect=AssertionError)):
            printing.prepare_default_print(p,self.root,path,sha256(raw).hexdigest(),self.root/'route.json',{},
                                           previous['measure_timeline'],previous,True,None)
        ir = final.require_project_policy(p,'3.5')
        g = p['arrangements']['guitar']
        self.assertEqual(ir['voice_policy_version'],'3.3')
        self.assertEqual(before,g['instrumental_voice_replay']['vocal_strum_evidence'])
        self.assertEqual(g['default_right_hand_plan']['bar_assignments'][0]['end_tick'],1440)
        self.assertEqual(g['default_right_hand_plan']['sections'][0]['acoustic_strum']['ge3'],12)
        with patch('listening_meter_projection.project_score',side_effect=rebar),patch('listening_score_decisions.apply_decisions'):
            self.assertTrue(replay(p)[1]['instrumental_arrangement_replayed'])

    def test_rebar_with_instrumental_intro_all_generations(self):
        for version in ('3.3','3.4','3.5','3.6','3.7'):
            p,_ = generate(self.root,version,intro=True)
            path = self.root/'project.json'
            raw = json.dumps(p).encode()
            path.write_bytes(raw)
            previous = deepcopy(p['accepted_vocal_project']['timing'])
            rebar(p)
            printing.prepare_default_print(p,self.root,path,sha256(raw).hexdigest(),self.root/'route.json',{},
                                           previous['measure_timeline'],previous,True,None)
            ir = final.require_project_policy(p,version)
            self.assertEqual(ir['voice_policy_version'],policy.voice_for(version))
            g = p['arrangements']['guitar']
            self.assertEqual(g['default_right_hand_policy_version'],policy.right_hand_for(version))
            self.assertIn(3,[b['measure'] for b in g['default_right_hand_plan']['bar_assignments']])
            with patch('listening_meter_projection.project_score',side_effect=rebar),patch('listening_score_decisions.apply_decisions'):
                self.assertTrue(replay(p)[1]['instrumental_arrangement_replayed'])

    def test_print_without_timing_change_uses_same_binding(self):
        p,_ = generate(self.root)
        previous = deepcopy(p['accepted_vocal_project']['timing'])
        before = deepcopy(p['arrangements']['guitar']['instrumental_voice_replay'])
        with patch('polyphonic_ir_v3.load_ymt3_cache',side_effect=AssertionError):
            printing.prepare_default_print(p,self.root,None,None,None,{},previous['measure_timeline'],previous,True,None)
        self.assertEqual(p['arrangements']['guitar']['instrumental_voice_replay'],before)

    def test_bass_rejects_mismatched_version(self):
        from score_audio_delivery import _verified_bass_policy
        p,_ = generate(self.root)
        g = p['arrangements']['guitar']
        self.assertIsNotNone(_verified_bass_policy(g))
        g['instrumental_arrangement_v2'][policy.KEY]='3.4'
        with self.assertRaises(ValueError):
            _verified_bass_policy(g)

    def test_bind_print_rejects_changed_sources_and_rules(self):
        p,_ = generate(self.root)
        b = p['arrangements']['guitar']['instrumental_voice_replay']
        vocal = b['vocal_strum_evidence']
        for obj,key in ((b['performance_protocol'],'recognition_config_digest'),(vocal,'input_binding_digest')):
            with patch.dict(obj,{key:'changed'}),self.assertRaises(ValueError):
                final.bind_print_voice(p,None,None,None,vocal_strum_evidence=vocal)

    def test_selected_actions_bypass_both_generation_entries(self):
        p = fixture()
        p['arrangements']['guitar']['selected_pattern_actions'] = [dict(id='selection')]
        path = self.root/'project.json'
        path.write_text(json.dumps(p),'utf8')
        with patch.object(final,'prepare_default_instrumentals',side_effect=AssertionError):
            final.finish_generated_guitar(p,self.root,self.root)
            self.assertEqual(final.finish_generated_file(path,self.root),p)

    def test_print_cache_and_frozen_files(self):
        printing.verify_strum_code()
        self.assertEqual(set(printing.STRUM_MODULES),
                         {'accompaniment_observations_v38','vocal_cleanup_v38','accompaniment_plan_v38','accompaniment_plan_v39',
                          'accompaniment_plan_v310','default_guitar_song_plan_v24','default_guitar_song_plan_v25',
                          'default_guitar_song_plan_v26','default_guitar_song_plan_v27',
                          'accompaniment_observations_v311','accompaniment_plan_v311','accompaniment_phrase_recovery',
            'accompaniment_plan_v312','default_guitar_song_plan_v28',
                          'guitar_harmony_coverage','guitar_source_bass_acceptance',
                          'guitar_readable_arrangement','guitar_capo',
                          'guitar_phrase_correspondence','guitar_articulation_evidence','instrumental_techniques',
                          'guitar_finger_continuity','guitar_technique_notation',
                          'measure_row_policy','instrumental_pure_strum_v4','guitar_instrumental_expression',
                          'accompaniment_rebar','reviewed_bar_boundaries','piano_v2_notation','../desktop/prepare_vocal_print',
                          '../desktop/print_score','harmony_v2_guitar','score_follow_render','score_follow_sources',
                          'score_follow_schema','guitar_repeat_score',
                          'accompaniment_export','export_timing_revision','right_hand_audition',
                          'accompaniment_policy','vocal_guitar_strum_evidence','default_guitar_song_plan_v21',
                          'guitar_strum_continuity','default_guitar_song_plan_v22','default_guitar_windows_v22',
                          'instrumental_pure_strum_v2','strum_transcription_evidence','strum_transcription_solver',
                          'strum_effective_gate','strum_interlude_v37','instrumental_pure_strum_v3','default_guitar_song_plan_v23',
                          'source_accompaniment_quality','piano_original_v38','piano_v2_form','piano_v2_patterns','piano_v2_fingering','piano_v2_validate','piano_v2_pedal','piano_v2_voicing','instrumental_fingerstyle_v2',
                 'piano_v2_source','piano_v2_arrange','piano_v2_stage',
                          'audit_piano_v2','piano_v2_audio','../desktop/pdf_delivery','default_guitar_realization',
                          'instrumental_arrangement_v2','instrumental_rhythm_v2','instrumental_finalization_v2',
                          'guitar_pattern_performance','printed_guitar_baseline','score_audio_delivery',
                          'guitar_performance_actions','guitar_pattern_selection','guitar_strum_notation',
                          'guitar_rhythm_beams','instrumental_entry_gate','instrumental_pure_strum',
                          'polyphonic_ir_v3','voice_decomposition_v3','guitar_variable_repeat','guitar_performing_score',
                          'shared_original_picking'})
        directory = ROOT/'程序/HTML/printing'
        data = b''.join(p.name.encode()+p.read_bytes().replace(b'\r\n',b'\n')
                        for p in sorted(directory.glob('*.py'),key=lambda p:p.name))
        self.assertEqual(sha256(data).hexdigest(),'2d4b529b63f13f19197d2ef4bacbfe905196ccc0be0c7df9f3d9cfd98efeb6d6')
        self.assertEqual(sha256(CONFIG.read_bytes().replace(b'\r\n',b'\n')).hexdigest(),
                         '3969ea826ff850ba838eb82d1b5a27e477704ed3b0400eb207b4c1cfcba8a3ee')

    def test_frozen_release_first_install_and_no_overwrite(self):
        # 在临时目录接收真实独立发布包。源曲库只读。
        song = '孙燕姿 - 当冬夜渐暖'
        source = ROOT/RECEIVED
        client = self.root/RECEIVED
        client.mkdir(parents=True)
        manifest = '全部乐谱.download.json'
        raw = (source/manifest).read_bytes()
        digest = sha256(raw).hexdigest()
        snapshot = json.loads(raw)
        with self.assertRaisesRegex(ValueError,'历史'):
            publisher.require_refreshable(snapshot,song)
        publisher.require_refreshable(snapshot,'孙燕姿 - 童谣1987')
        (client/manifest).write_bytes(raw)
        for f in snapshot['files']:
            # 安装后跟谱会核对整个四轨账本及历史十件套。
            if f['song']==song or f['song'] in snapshot['guitar_audio_revisions']['songs']:
                target = client/f['path']
                target.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(source/f['path'],target)
        release, = (ROOT/'可编辑工程'/song).glob('*/release_v33')
        archive = self.root/'bundle.zip'
        with ZipFile(archive,'w') as bundle:
            bundle.writestr('task_id.txt',release.parent.name)
            for name in publisher.BINDING_FILES | {'binding.json'}:
                bundle.write(release/name,'release_v33/'+name)
            for ext,path in publisher.archives(ROOT,song).items():
                bundle.write(path,'piano'+ext)
        installed = publisher.install_bundle(self.root,song,digest,archive)
        self.assertTrue(installed.is_dir())
        with self.assertRaisesRegex(ValueError,'历史'):
            publisher.install_bundle(self.root,song,digest,archive)
