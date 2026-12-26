"""Read-only library check. Compare the clean Stage 3 score and independently replay each binding."""
from argparse import ArgumentParser
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import patch

from accompaniment_analysis import SongClock
from guitar_capo import capo_at
from guitar_performance_actions import validate_effective_bindings
from guitar_technique_notation import LETTERS
from guitar_variable_repeat import measure_timeline
from harmony_v2_guitar import _digest
from instrumental_finalization_v2 import bind_print_voice, replay_final_project
from instrumental_rhythm_v2 import prepare_default_instrumentals
from instrumental_techniques import KINDS, VERSION
from printed_guitar_baseline import file_hash
from test_harmony_v2_round1 import library_sources
from verify_instrumental_pure_strum import prepare, verify_actions, in_section


def stage_three_evidence(evidence):
    old = deepcopy(evidence)
    del old['technique_policy_version']
    policy = {k:old[k] for k in ('voice_policy_version','drums_available','drums',
                                 'finger_policy_version','pure_strum_policy_version')}
    old['digest'] = _digest([old['input_binding_digest'],old['gate'],old['melody'],policy])
    return old


def verify_waveforms(guitar, voice, sections):
    """Measure isolated playback notes so concurrent bass and harmony cannot mask a transient."""
    import numpy as np
    from guitar_pattern_performance import performance_notes
    from score_audio_delivery import SAMPLE_RATE, guitar_buffer, performance_dynamics
    sr,clock = SAMPLE_RATE, SongClock(voice)
    played = performance_dynamics(guitar,performance_notes(guitar),sections)
    notes = {n['id']:n for n in played}
    results = []
    for t in guitar['instrumental_techniques']:
        a,b = notes[t['from_note_id']],notes[t['to_note_id']]
        row = dict(id=t['id'],kind=t['kind'],from_velocity=a['velocity'],to_velocity=b['velocity'])
        assert not b.get('melody_accent') and b['legato_in']==t['kind']
        if t['kind']=='slide':
            # Isolate this glide even when the same oscillator slides again.
            a = dict(a,legato_in=None) if a.get('legato_in')=='slide' else a
            b = dict(b,legato_out=None)
            origin = clock.seconds(a['start_tick'])
            n = round((clock.seconds(b['start_tick'])-origin)*sr)
            wave = guitar_buffer([a,b],clock,n+sr//10,[],sr,origin)
            zeros = np.flatnonzero((wave[1:]>0)&(wave[:-1]<=0))
            times = zeros-wave[zeros]/(wave[zeros+1]-wave[zeros])
            actual = sr/np.diff(times)
            centres = (times[:-1]+times[1:])/2
            f1,f2 = [440*2**((note['pitch_midi']-69)/12) for note in (a,b)]
            offset = min(2500, n//2, round((clock.seconds(b['end_tick'])-clock.seconds(b['start_tick']))*sr/2))
            hz = [float(actual[np.argmin(abs(centres-tick))]) for tick in (n-offset,n,n+offset)]
            assert abs(hz[0]-f1)<.5 and abs(hz[2]-f2)<.5 and min(f1,f2)<hz[1]<max(f1,f2), (t['id'],hz)
            steps = min(n, round(sr*.04))
            row.update(hz=hz,offset_frames=offset,max_step=float(abs(np.diff(wave[n-steps:n+steps])).max()))
        else:
            def rms(kind):
                target = dict(b,legato_in=kind,legato_out=None)
                wave = guitar_buffer([target],clock,350,[],sr,clock.seconds(b['start_tick']))
                return float(np.sqrt(np.mean(wave**2)))
            row.update(rms_ratio=rms(b['legato_in'])/rms(None))
            assert row['rms_ratio']<.4
        results.append(row)
    return results


def inspect(song, path, snapshot=None):
    p, route, options, harmonic = prepare(path)
    prior = None if snapshot else deepcopy(p)
    prepare_default_instrumentals(p, **options)
    g = p['arrangements']['guitar']
    r = p['instrumental_arrangement_v2']
    v = p['accepted_vocal_project']
    evidence = r['replay']['evidence']
    assert evidence['technique_policy_version'] == g['default_right_hand_plan']['technique_policy_version'] == VERSION
    if r.get('pure_strum_policy_version') in (3,4):
        rebuilt,_ = replay_final_project(p['shared_analysis'],v,g)
        old = deepcopy(rebuilt['arrangements']['guitar'])
        assert old['instrumental_techniques']==g['instrumental_techniques']
        old['default_right_hand_plan'].pop('technique_policy_version')
        assert not {i for e in g['default_pattern_actions'] if e.get('pattern_id')=='INST_PURE_STRUM'
                    for i in e['note_ids']}.intersection(
                        t[k] for t in g['instrumental_techniques'] for k in ('from_note_id','to_note_id'))
    elif snapshot:
        d = json.loads(snapshot.read_bytes())
        assert d['song'] == song
        old = d['g']
    else:
        prepare_default_instrumentals(prior, **options, bound_evidence=stage_three_evidence(evidence))
        old = prior['arrangements']['guitar']
    matches = {}
    for field in ('notes', 'attack_events', 'default_pattern_actions', 'pure_strum_sections', 'finger_barres'):
        matches[field] = dict(stage3=_digest(old.get(field)), stage4a=_digest(g.get(field)))
        assert matches[field]['stage3'] == matches[field]['stage4a'], (song,field)
    assert old['default_right_hand_plan'] == {k:v for k,v in g['default_right_hand_plan'].items()
                                              if k != 'technique_policy_version'}
    strums = verify_actions(p)
    sections = [s for s in p['shared_analysis']['sections'] if s['kind'] in KINDS]
    lead = [n for n in g['notes'] if n['role']=='instrumental_melody']
    intro = [n for n in lead if any(s['kind']=='intro' and in_section(n,s) for s in sections)]
    pairs = {(a['id'],b['id']):(a,b) for a,b in zip(lead,lead[1:])}
    counts = Counter(n['start_tick'] for n in g['notes'])
    bars, clock = measure_timeline(p), SongClock(v)
    events = []
    for t in g['instrumental_techniques']:
        a,b = pairs[t['from_note_id'], t['to_note_id']]
        s, = [s for s in sections if in_section(a,s) and in_section(b,s)]
        bar, = [m for m in bars if in_section(a,m) and in_section(b,m)]
        assert t['measure']==bar['number'] and a['string']==b['string'] and a['end_tick']==b['start_tick']
        assert not b.get('melody_accent') and counts[b['start_tick']] == 1 and not t['right_hand_reattack']
        assert not any(in_section(a,x) or in_section(b,x) for x in g['pure_strum_sections'])
        assert not {a['id'],b['id']}.intersection(r['protected_note_ids'])
        assert capo_at(g,a['start_tick'])==capo_at(g,b['start_tick'])
        dt = clock.seconds(b['start_tick'])-clock.seconds(a['start_tick'])
        assert 0 < dt <= .320000001 and 0 < a['end_tick']-a['start_tick'] <= 240
        assert 0 < abs(a['fret']-b['fret']) <= 3
        events.append(dict(t, section=s.get('label',s['kind']), letter=LETTERS[t['kind']], seconds=round(dt,6)))
    assert max(Counter(t['measure'] for t in events).values(), default=0) <= 2
    binding = validate_effective_bindings(g)
    bind_print_voice(p,path,file_hash(path),path.parent/'guitar/repeat_plan.json',harmony_evidence=harmonic)
    with patch('instrumental_arrangement_v2.build_entry_gate',side_effect=AssertionError('重新门控')), \
         patch('instrumental_arrangement_v2.extract_melody',side_effect=AssertionError('重新提取')), \
         patch('harmonic_drum_adaptive.read_cached_feature',side_effect=AssertionError('读取缓存')), \
         patch('polyphonic_ir_v3.load_ymt3_cache',side_effect=AssertionError('读取多音缓存')), \
         patch('numpy.load',side_effect=AssertionError('读取数组缓存')):
        rebuilt,check = replay_final_project(p['shared_analysis'],v,g)
        assert check['instrumental_arrangement_replayed'] and _digest(rebuilt['instrumental_arrangement_v2'])==_digest(r)
        assert rebuilt['arrangements']['guitar']['instrumental_techniques']==g['instrumental_techniques']
    return dict(song=song,notes=len(g['notes']),leads=len(lead),intro=len(intro),matches=matches,
                audio=verify_waveforms(g,v,p['shared_analysis']['sections']),
                pickup=bool(bars[0].get('pickup')),policy=VERSION,
                accents=sum(bool(n.get('melody_accent')) for n in intro),strums=len(strums),
                pure=[s.get('section_id') for s in g['pure_strum_sections']],conflicts=0,bindings=binding,
                counts={k:sum(t['letter']==k for t in events) for k in 'HPS'},offline=True,events=events)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--baseline',type=Path,help='可选的改动前快照目录，缺省从入账材料按 Stage 3 复算')
    parser.add_argument('--expect-intro',nargs='*',default=[])
    args = parser.parse_args()
    expected = dict(setting.rsplit('=',1) for setting in args.expect_intro)
    sources = library_sources()
    assert __debug__ and len(sources)==23
    results = []
    for i,(song,path) in enumerate(sources.items()):
        result = inspect(song,path,args.baseline/f'{i:02}.json' if args.baseline else None)
        for title in song.split(' - '):
            if title in expected:
                assert (result['intro'],result['accents'])==tuple(map(int,expected.pop(title).split('/')))
        results.append(result)
        print(json.dumps(result,ensure_ascii=False),flush=True)
    assert not expected and sum(len(r['pure']) for r in results)==4 and sum(r['strums'] for r in results)==233


if __name__ == '__main__':
    main()
