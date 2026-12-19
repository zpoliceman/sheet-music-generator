"""Anonymous, CPU-only checks for the production transcription and melody paths."""
import gzip
import hashlib
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import soundfile as sf

import polyphonic_ir_v3 as ir
import polyphonic_transcribe_v3 as transcription
import voice_decomposition_v3 as voices
from accompaniment_analysis import SongClock
from instrumental_arrangement_v2 import _read_bound_evidence, _voice_policy
from instrumental_fingerstyle_v2 import plan_positions
from harmony_v2_guitar import _digest
from piano_v2_voicing import melody_octaves
from test_inst_v31_ir import note, Measured
from test_inst_v31_voices import event
from test_instrumental_v2 import fixture
from test_polyphonic_v3 import model_note

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"desktop"))
import worker


class CacheSafety(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runtime = self.root/"runtime"
        self.stems = {k:self.root/(k+".wav") for k in ("other","accompaniment")}
        for f in self.stems.values():
            sf.write(f,np.zeros(32000),16000)
        self.demucs = self.root/"demucs.json"
        worker.write(self.demucs,dict(checks=dict(demucs_short_inference=dict(
            outputs={k:str(v) for k,v in self.stems.items()}))))
        self.binding = {k:dict(sha256=worker.sha(p),path=str(p)) for k,p in self.stems.items()}
        policy = ir.cache_policy(*(v["sha256"] for v in self.binding.values()))
        self.key = ir.cache_key(policy)
        tracks = {v:[] for v in ir.VIEWS}
        tracks["other_mid"] = [model_note(.25,"other_mid")]
        self.payload = dict(schema_version=1,key=self.key,binding=policy,tracks=tracks,
                            duration_seconds=2.,sample_rate=16000,channels=1)
        self.path = self.runtime/f"ymt3_v1_{self.key}.json.gz"
        self.reports = self.root/"attempts"/"new"/"reports"
        self.op = SimpleNamespace(request=dict(ymt3_policy="required",action="rearrange"))
        self.model = self.root/"model"
        self.model.write_bytes(b"test")
        self.enterContext(patch("platform_runtime.yourmt3_paths",
                                return_value=(Path(sys.executable),self.model,self.runtime)))

    def test_shipped_precedes_shadow_and_missing_is_fatal(self):
        folder = self.root/"shipped"
        folder.mkdir()
        file = folder/self.path.name
        file.write_bytes(gzip.compress(json.dumps(self.payload).encode()))
        (folder/"shipped_sha256.json").write_text(json.dumps({self.key:worker.sha(file)}))
        self.runtime.mkdir()
        self.path.write_bytes(b"shadow")
        with patch.object(ir,"CACHE_DIR",folder):
            self.assertTrue(ir.load_ymt3_cache(self.binding,self.runtime)["shipped"])
            with self.assertRaises(ValueError):
                ir.runtime_cache_dir(folder/"nested")
            with patch("polyphonic_ir_v3.checked_path",return_value=folder.resolve()):
                with self.assertRaises(ValueError):
                    ir.runtime_cache_dir(self.runtime)
            with self.assertRaises(ValueError):
                transcription._write_cache(self.path,self.payload)
            file.unlink()
            with self.assertRaises(ValueError):
                ir.load_ymt3_cache(self.binding,self.runtime)

    def test_alias_is_rejected(self):
        link=self.root/"alias"
        try:
            link.symlink_to(ir.CACHE_DIR,target_is_directory=True)
        except OSError:
            with patch("polyphonic_ir_v3.checked_path",return_value=ir.CACHE_DIR.resolve()):
                with self.assertRaises(ValueError):
                    ir.runtime_cache_dir(link)
            return
        with self.assertRaises(ValueError):
            ir.runtime_cache_dir(link)

    def test_attempts_rearrange_then_resume_hit(self):
        def command(args,log):
            self.assertEqual(args[0],Path(sys.executable))
            for k,p in self.stems.items():
                self.assertEqual(args[args.index("--"+k)+1],p.resolve())
            transcription._write_cache(self.path,self.payload)
        self.op.command=command
        with patch.object(ir,"CKPT_SHA256",worker.sha(self.model)):
            policy=ir.cache_policy(*(v["sha256"] for v in self.binding.values()))
            self.payload.update(binding=policy,key=ir.cache_key(policy))
            self.path=self.runtime/f'ymt3_v1_{ir.cache_key(policy)}.json.gz'
            self.assertFalse(worker.prepare_transcription(self.op,self.demucs,self.reports)["cache_hit"])
            self.op.request["action"]="resume"
            self.op.command=lambda *args:self.fail("cache not reused")
            report=worker.prepare_transcription(self.op,self.demucs,self.reports)
            self.assertTrue(report["cache_hit"])
            self.assertEqual(report["note_counts"]["other_mid"],1)
            p=self.root/"project.json"
            worker.write(p,{})
            with self.assertRaises(ValueError):
                worker.verify_transcription(p,report,self.reports)

    def test_off_never_reads_auto_only_missing_required_fails(self):
        self.model.unlink()
        with self.assertRaises(FileNotFoundError):
            worker.prepare_transcription(self.op,self.demucs,self.reports)
        self.op.request["ymt3_policy"]="auto"
        self.assertTrue(worker.prepare_transcription(self.op,self.demucs,self.reports)["review_required"])
        self.runtime.mkdir()
        self.path.write_bytes(b"broken")
        with self.assertRaises(ValueError):
            worker.prepare_transcription(self.op,self.demucs,self.reports)
        self.op.request["ymt3_policy"]="off"
        with patch.object(ir,"load_ymt3_cache",side_effect=AssertionError):
            worker.prepare_transcription(self.op,self.demucs,self.reports)
        with patch.object(voices,"load_ymt3_cache",side_effect=AssertionError):
            self.assertIsNone(voices.analyze_sections({},[],{},None,use_ymt3=False))

    def test_invalid_samples_duration_and_notes(self):
        for change in (dict(duration_seconds=float("nan")),dict(sample_rate=0),dict(channels=3),
                       dict(duration_seconds=.1),dict(tracks={v:[] for v in ir.VIEWS})):
            with self.assertRaises(ValueError):
                ir.validate_transcription({**self.payload,**change})
        sf.write(self.stems["other"],np.zeros(10),16000)
        with self.assertRaises(ValueError):
            transcription.inspect_audio(self.stems.values())
        sf.write(self.stems["other"],np.full(32000,np.nan),16000,subtype="FLOAT")
        with self.assertRaises(ValueError):
            transcription.inspect_audio(self.stems.values())

    def test_checkpoint_conflict_and_input_change(self):
        self.op.request["ymt3_policy"]="auto"
        with self.assertRaisesRegex(ValueError,"摘要"):
            worker.prepare_transcription(self.op,self.demucs,self.reports)
        transcription._write_cache(self.path,self.payload)
        with patch.object(worker,"sha",side_effect=[worker.sha(p) for p in self.stems.values()]+["changed"]):
            with self.assertRaisesRegex(ValueError,"变化"):
                worker.prepare_transcription(self.op,self.demucs,self.reports)


class Melody(unittest.TestCase):
    def test_non_cascading_and_fourth_partial(self):
        spec=Measured()
        rows=[note("other_mid",pitch=p,program=27,family="guitar") for p in (72,60,48)]
        for upper,expected in ((.65,[48,72]),(.2,[48])):
            spec.measure_note=lambda t,p:dict(pan=0.,e_l=.02,e_r=.02,rise_dom=.4,rise_l=.4,rise_r=.4,
                rel_e={48:1.,60:.4,72:upper}[p],oct_below_ratio=1.5)
            result=ir.build_clean_events(rows,spec,voice_policy_version="3.2")
            self.assertEqual([n["pitch"] for n in result],expected)

    def test_independent_octave_and_legacy_piano(self):
        low=event(.1,53,rise=.3)
        for views in (set(ir.VIEWS),{"other_mid","acc_mid"}):
            high=event(.1,65,views=views,energy=.6,rise=.9)
            high["oct_below_ratio"]=1.5
            self.assertTrue(ir.independent_octave(high,low))
        self.assertTrue(ir.independent_octave(event(.1,65,views={"other_mid"},rise=.1),low))

    def test_continuity_and_repeating_high_vs_four_views(self):
        high=event(0.,80,energy=.23)
        high.update(e_l=.004,e_r=.004)
        low=event(0.,67,energy=.9)
        groups=[[high,low],[event(.5,68)],[dict(high,start=1.)]]
        bars=[dict(start_tick=t,end_tick=t+960) for t in (0,960)]
        clock=SimpleNamespace(tick=lambda x:960*x)
        self.assertIn(id(low),voices._foreground_support(groups,bars,clock))
        high["views"]=set(ir.VIEWS)
        self.assertNotIn(id(low),voices._foreground_support(groups,bars,clock))

    def test_single_accompaniment_loses_to_mid(self):
        high=event(0.,82,views={"acc_mid"})
        low=event(.01,67,views={"other_mid","acc_mid"})
        spec=SimpleNamespace(voice_policy_version="3.2")
        self.assertEqual(voices._phrase_lead([[high,low]],spec,None,[],None),[low])

    def test_pad_requires_anchor_and_solo(self):
        a=event(0.,65)
        n=event(.4,68,family="strings_ensemble",drum_band_share=.1)
        self.assertEqual(voices._pad_solos([n]),set())
        self.assertEqual(voices._pad_solos([a,n]),{id(n)})
        self.assertFalse(voices._pad_solos([a,n,dict(n,pitch=72)]))
        for changes in (dict(family="synth_pad"),dict(drum_band_share=None),dict(acoustic_source="accompaniment")):
            self.assertFalse(voices._pad_solos([a,dict(n,**changes)]))

    def test_left_channel_restrike_and_flat_echo(self):
        spec=ir.StereoAnalyzer.__new__(ir.StereoAnalyzer)
        spec.valid=True
        spec.t0=0.
        spec._sample_end=1.
        spec.times=np.arange(100)/100
        for name in ("bandL","bandR","bandLc","bandRc","bandM"):
            setattr(spec,name,np.ones((100,88)))
        line=[event(.1,60,end=.55),event(.48,60,rise=.01,end=.9)]
        self.assertEqual(voices._merge_echoes(line,spec)[0]["end"],.9)
        spec.bandL[23:41,39]=0.
        self.assertEqual(len(voices._merge_echoes(line,spec)),2)

    def test_acoustic_end_needs_absolute_level_and_drum_measurement(self):
        clock=SimpleNamespace(tick=lambda t:t*960,project={})
        for amp,share,want in ((.002,.1,0),(.09,None,0),(.09,.6,0),(.09,.1,1)):
            spec=ir.StereoAnalyzer.__new__(ir.StereoAnalyzer)
            spec.times=np.arange(200)/100
            spec.bandL=spec.bandR=np.zeros((200,88))
            spec.bandL[100:,47]=amp
            spec.t0=0
            spec.sr=16000
            spec.y=(amp*np.sin(2*np.pi*415.3*np.arange(32000)/16000))[:,None]
            spec.acoustic_source="other"
            spec.measure_note=lambda *args,**kwargs:dict(e_l=amp,e_r=amp,rise_dom=.9,rel_e=1.,
                                                        drum_band_share=share,oct_below_ratio=.2)
            line=[dict(event(t,67),program=0) for t in (.1,.3,.5)]
            rows=voices._acoustic_fill(line,spec,clock,dict(end_seconds=1.75),
                                         [dict(start_seconds=0,end_seconds=1.75)],[{}],{})
            self.assertEqual(len(rows),want)
            if want:
                self.assertEqual((rows[0]["views"],rows[0]["ymt3_supported"],rows[0]["recovered_by"]),
                                 ((),False,"acoustic_cadence"))

                middle=voices._acoustic_fill([*line,dict(event(1.7,69),program=0)],spec,clock,
                    dict(end_seconds=1.8),[dict(start_seconds=0,end_seconds=1.8)],[{}],{})
                self.assertEqual(middle[0]["recovered_by"],"acoustic_gap")

    def test_frozen_strum_is_not_reclassified_after_recovery(self):
        import instrumental_pure_strum as pure
        sec=dict(kind="intro",start_tick=0,end_tick=1920,id="s")
        before=dict(row=dict(is_pure_strum=True,reasons=[],section_id="s",start_tick=0,end_tick=1920),
                    clusters=[dict(start_tick=0,size=3)])
        snapshot=dict(strum_before_recovery={"s":before})
        with patch.object(pure,"classify",side_effect=AssertionError),patch.object(
                pure,"realize",return_value=([dict(start_tick=0)],[])) as realize:
            audit,_,_=pure.plan(dict(sections=[sec]),snapshot,{}, {},[],SimpleNamespace(seconds=lambda x:x/960),
                                [],[],[],[],[])
            self.assertTrue(audit["pure_strum_sections"])
            self.assertEqual(realize.call_args.args[1],before["clusters"])

    def test_version_and_direction(self):
        for version in ("3.1","3.2"):
            policy=_voice_policy({},version=version)
            evidence=dict(input_binding_digest="x",gate={},melody={},**policy,digest=_digest(["x",{},{},policy]))
            self.assertEqual(_read_bound_evidence(evidence,"x")[2],policy)
            with self.assertRaises(ValueError):
                _read_bound_evidence(dict(evidence,voice_policy_version="4"),"x")
        p=fixture()
        clock=SongClock(p["accepted_vocal_project"])
        g=p["arrangements"]["guitar"]
        g["configuration"]["capo_fret"]=0
        ns=[dict(start_tick=t,end_tick=t+120,source_attack_seconds=clock.seconds(t),
                 source_request_pitch_midi=m,section_id="a",onset_strength=.8,relative_peak=.8)
            for t,m in zip((0,480,960),(60,67,60))]
        plan_positions(g,clock,[],ns,clock.project["timing"]["measure_timeline"],voice_policy_version="3.2")
        self.assertEqual(ns[1]["pitch_midi"]-ns[0]["pitch_midi"],7)
        self.assertTrue(all(n["fret"]<=12 for n in ns))
        rows=[dict(on_tick=i*240,source_pitch_midi=p) for i,p in enumerate([55,63,55])]
        self.assertEqual(melody_octaves(rows,clock,voice_policy_version="3.2"),[67,75,67])

    def test_weak_single_not_admitted_or_substituted_for_pad(self):
        spec=SimpleNamespace(voice_policy_version="3.2",has_stereo=False)
        weak=event(.3,73,rise=.22,energy=.24,views={"other_mid"})
        block=event(.3,72,rise=.5,energy=.25,views=set(ir.VIEWS),family="strings_ensemble",drum_band_share=.1)
        rows=[event(0,67),weak,block,event(.6,68),event(.9,64,rise=.28,views={"acc_mid"})]
        parts=voices.decompose_section_voices(rows,spec,[],None,[],allow_basic_pitch=False)
        self.assertEqual([n["pitch"] for n in parts["lead_voice"]],[67,68])
        self.assertIn(weak,parts["inner_voices"])
        self.assertFalse(voices._single_attack(dict(weak,rise_dom=.9),verified=False))
        spec.voice_policy_version="3.1"
        self.assertIn(weak,voices.decompose_section_voices(rows,spec,[],None,[])["lead_voice"])

    def test_short_double_spike_is_decided_against_original_neighbors(self):
        zone=[dict(start_seconds=0,end_seconds=2)]
        line=[event(i*.22,p,end=i*.22+.16,views={"other_soft_l"})
              for i,p in enumerate([69,66,71,81,62,71,69])]
        inner=[]
        kept=voices._reject_spikes(line,inner,zone)
        self.assertEqual([n["pitch"] for n in kept],[69,66,71,71,69])
        self.assertEqual([n["pitch"] for n in inner],[81,62])
        self.assertEqual(voices._reject_spikes(line[2:4]+[event(.8,79)],[],zone)[1]["pitch"],81)

    def test_unverified_unison_extends_hold_without_rearticulation(self):
        spec=SimpleNamespace(has_restrike=lambda *a:False,has_local_reattack=lambda *a:False)
        n=event(.1,55,end=.4)
        echo=event(.48,55,end=1.35,rise=0.,views={"acc_mid"})
        voices._carry_release([n,echo],spec)
        self.assertEqual(n["end"],1.35)
        spec.has_restrike=lambda *a:True
        n["end"]=.4
        voices._carry_release([n,echo],spec)
        self.assertEqual(n["end"],.4)

    def test_weak_chord_does_not_mask_ornament_or_block_new_register(self):
        spec=SimpleNamespace(bandL=True)
        old=event(.1,54,energy=1.,end=1.6)
        group=[event(.5,76,energy=.32),event(.5,57,energy=.38)]
        with patch.object(voices,"_residual",side_effect=lambda s,p,t:{54:.04,57:.035,76:.014}[p]):
            self.assertGreater(voices._sustain(old,group,spec,[event(.8,68)]),0)
            group[0]["rel_e"]=.94
            self.assertEqual(voices._sustain(old,group,spec,[event(.8,74)]),0)

    def test_quiet_moving_guitar_line_over_sustained_bass(self):
        with patch.object(voices,"_residual",side_effect=lambda s,p,t:.05 if p==50 else .008):
            credit=voices._sustain(event(.1,50,end=1.5,energy=1.),[event(.5,66,family="guitar",energy=.24)],
                SimpleNamespace(bandL=True),[event(.8,64,family="guitar",energy=.15)])
            self.assertEqual(credit,0)

    def test_piano_does_not_break_small_steps_to_fit_high_register(self):
        clock=SimpleNamespace(seconds=lambda t:t/960)
        pitches=[68,73,82,80,77,82,85,82,80,71,68]
        rows=[dict(on_tick=i*180,source_pitch_midi=p) for i,p in enumerate(pitches)]
        result=melody_octaves(rows,clock,voice_policy_version="3.2")
        self.assertTrue(all(60<=p<=84 for p in result))
        for i in range(1,len(pitches)):
            delta=pitches[i]-pitches[i-1]
            if abs(delta)<=4:
                self.assertEqual(result[i]-result[i-1],delta)

    def test_high_phrase_preserves_steps_and_returns_to_treble_string(self):
        project=fixture()
        clock=SongClock(project["accepted_vocal_project"])
        g=project["arrangements"]["guitar"]
        g["configuration"]["capo_fret"]=1
        notes=[dict(start_tick=t,end_tick=t+120,source_attack_seconds=t/960,source_request_pitch_midi=p,
                    section_id="x",onset_strength=.9,relative_peak=.8)
               for t,p in zip([0,240,480,720,960,1200,1440,1680,1920,2160,3600,4080,4560],
                              [82,80,77,82,85,82,80,68,72,70,67,67,68])]
        extended=SimpleNamespace(seconds=lambda t:t/960)
        bars=[dict(clock.project["timing"]["measure_timeline"][0],start_tick=0,end_tick=4800)]
        plan_positions(g,extended,[],notes,bars,voice_policy_version="3.2")
        self.assertEqual([n["pitch_midi"] for n in notes[:7]],[70,68,65,70,73,70,68])
        self.assertEqual([(n["string"],n["fret"]) for n in notes[-3:]],[(1,2),(1,2),(1,3)])


    def test_piano_short_boundary_keeps_next_step_reachable(self):
        clock=SimpleNamespace(seconds=lambda t:t/960)
        rows=[dict(on_tick=t,source_pitch_midi=p)
              for t,p in zip((0,480,720,960,1200,1440),(68,84,65,68,68,75))]
        played=melody_octaves(rows,clock,voice_policy_version="3.2")
        self.assertLessEqual(abs(played[2]-played[1]),12)
        self.assertEqual(played[3]-played[2],3)
        self.assertEqual(played[4],played[3])
