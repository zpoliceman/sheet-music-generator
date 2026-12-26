"""新老伴奏协议、印谱和钢琴/跟谱离线入口。"""
from contextlib import ExitStack
from copy import deepcopy
import importlib.util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import accompaniment_policy as policy
import default_guitar_song_plan_v21 as v21
import default_guitar_song_plan_v22 as v22
from harmony_v2_guitar import _digest
import instrumental_finalization_v2 as final
import instrumental_pure_strum_v2 as pure
import test_default_guitar_strum_replay as fixtures
from test_default_guitar_strum_replay import generate,replay,printing
from score_audio_delivery import PLAYBACK_DYNAMICS_VERSION


class Policy36(TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ,SMG_YOURMT3_CACHE_DIR=str(self.root),
                                    SMG_YOURMT3_EXPECTED='',SMG_YOURMT3_POLICY='required'))

    def test_policy_queries(self):
        self.assertEqual((policy.CURRENT,PLAYBACK_DYNAMICS_VERSION),('3.12','2'))
        for version,voice,right,pure_version,protocol in (
                ('3.3','3.2','v2.0',1,1),('3.4','3.3','v2.0',1,1),
                ('3.5','3.3','v2.1',1,2),('3.6','3.3','v2.2',2,3),('3.7','3.3','v2.3',3,4),
                ('3.8','3.3','v2.4',4,5),('3.9','3.3','v2.5',4,6),('3.10','3.3','v2.6',4,7),
                ('3.11','3.3','v2.7',4,8),('3.12','3.3','v2.8',4,9)):
            self.assertEqual((policy.voice_for(version),policy.right_hand_for(version),
                              policy.pure_strum_policy_for(version),policy.performance_protocol_for(version)),
                             (voice,right,pure_version,protocol))
            self.assertEqual(policy.is_vocal_right_hand(right),protocol>=2)
        self.assertTrue(policy.uses_vocal_strum('v2.2'))
        for f in (policy.pure_strum_policy_for,policy.performance_protocol_for):
            with self.assertRaises(ValueError):
                f('4.0')
        printing.verify_strum_code()

    def test_offline_protocol_three(self):
        p,_=generate(self.root,'3.6',True)
        g=p['arrangements']['guitar']
        b=g['instrumental_voice_replay']
        protocol=b['performance_protocol']
        self.assertEqual(protocol['version'],3)
        self.assertEqual(protocol['recognition_config_digest'],v22.recognition_config_digest())
        self.assertEqual(protocol['pure_strum_config_digest'],pure.pure_strum_config_digest())
        self.assertEqual(protocol['pure_strum_policy_version'],2)
        self.assertEqual(protocol['strum_evidence_digest'],b['vocal_strum_evidence']['digest'])
        self.assertEqual(protocol['continuity_evidence_digest'],_digest(g['default_right_hand_plan']['continuity_evidence']))
        self.assertIs(type(g['default_right_hand_plan']['version']),int)
        self.assertEqual(g['default_right_hand_plan']['version'],2)
        with ExitStack() as stack:
            for name in ('soundfile.SoundFile','polyphonic_ir_v3.load_ymt3_cache',
                         'voice_decomposition_v3.load_ymt3_cache','vocal_guitar_strum_evidence.extract_evidence',
                         'instrumental_arrangement_v2.build_entry_gate','socket.socket.connect'):
                stack.enter_context(patch(name,side_effect=AssertionError(name)))
            for _ in range(2):
                rebuilt,status=replay(p)
                self.assertTrue(status['instrumental_arrangement_replayed'])
                self.assertEqual(final._performance_data(g),final._performance_data(rebuilt['arrangements']['guitar']))

    def test_every_digest_and_version_checked(self):
        p,_=generate(self.root,'3.6')
        b=p['arrangements']['guitar']['instrumental_voice_replay']
        protocol=b['performance_protocol']
        for key in ('digest','version','recognition_config_digest','pure_strum_config_digest',
                    'strum_evidence_digest','continuity_evidence_digest','pure_strum_policy_version',
                    'default_right_hand_policy_version',policy.KEY):
            with self.subTest(key=key),patch.dict(protocol,{key:'changed'}):
                with self.assertRaises(ValueError):
                    replay(p)
                with self.assertRaises(ValueError):
                    final.require_project_policy(p,'3.6')

    def test_recomputed_fake_plan_flags_and_actions_rejected(self):
        original,_=generate(self.root,'3.6')
        for case in ('qualified','sustained','action','recovery','recognition'):
            p=deepcopy(original)
            g=p['arrangements']['guitar']
            b=g['instrumental_voice_replay']
            plan=g['default_right_hand_plan']
            if case in ('qualified','sustained'):
                plan['continuity_evidence'][case]=True
                plan['continuity_evidence_digest']=_digest(plan['continuity_evidence'])
            elif case=='recognition':
                plan['recognition_config_digest']=v21.recognition_config_digest()
            elif case=='action':
                g['default_pattern_actions'][0]['dynamic']='f'
            else:
                g['default_pattern_actions'][0]['rhythmic_recovery']=dict(seconds=1.,supporting_measures=[2,3])
            final._bind_performance(g,b)
            with self.subTest(case=case),self.assertRaises(ValueError):
                replay(p)

    def test_release_piano_round_trip(self):
        fixtures.Replay.check_snapshot(self,'3.6')

    def test_historical_replay_unchanged(self):
        self.assertTrue(v21.recognition_config_digest().startswith('79d46f7a756e6fe5'))
        for version in ('3.3','3.4','3.5'):
            p,_=generate(self.root,version,True)
            g=p['arrangements']['guitar']
            b=g['instrumental_voice_replay']
            self.assertNotIn('pure_strum_config_digest',b['instrumental_evidence'])
            self.assertNotIn('continuity_evidence_digest',b['performance_protocol'])
            with patch.object(pure,'plan',side_effect=AssertionError),patch.object(v22,'plan_song',side_effect=AssertionError):
                rebuilt,_=replay(p)
            self.assertEqual(final._performance_data(g),final._performance_data(rebuilt['arrangements']['guitar']))

    def test_rearrange_stage_and_publish_requests(self):
        spec=importlib.util.spec_from_file_location('server',fixtures.ROOT/'服务器制谱.py')
        server=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(server)
        audio,lyrics=self.root/'song.wav',self.root/'lyrics.txt'
        audio.touch()
        lyrics.touch()
        task=self.root/'task.json'
        task.write_text(json.dumps(dict(inputs=dict(audio=str(audio),lyrics=str(lyrics)))),'utf8')
        args=[str(audio),str(lyrics),'--resume-task',str(task),'--rearrange','--accompaniment-policy','3.6']
        with patch.object(server,'run_worker') as worker,patch.object(server,'publish_new_song') as publish:
            server.main([*args,'--stage-dir',str(self.root)])
            server.main([*args,'--publish-v3'])
            for call in (worker,publish):
                request=call.call_args.args[1]
                self.assertEqual((request['action'],request[policy.KEY],request['ymt3_policy']),
                                 ('rearrange','3.6','required'))
