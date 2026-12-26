"""曲库只读验收。输出每首一行 JSON，命令行指定需要固定主音和重音数的前奏。"""
from argparse import ArgumentParser
from copy import deepcopy
import json
from pathlib import Path
import sys
from unittest.mock import patch

from accompaniment_arrange import TUNING
from approved_guitar_grips import approved_fingering, require_printed
from default_guitar_realization import sweep_strings
from guitar_finger_continuity import validate_finger_continuity
from guitar_pattern_performance import performance_notes
from guitar_performance_actions import validate_effective_bindings
from harmonic_drum_adaptive import refresh_shared, print_cache_dirs, replay_evidence
from harmony_v2_guitar import _digest
from instrumental_finalization_v2 import bind_print_voice, replay_final_project
from instrumental_pure_strum import PATTERN, LEAD_FIELDS
from instrumental_rhythm_v2 import prepare_default_instrumentals, _verify_final_attacks
from listening_meter_projection import project_score
from listening_score_decisions import apply_decisions
from printed_guitar_baseline import file_hash
from test_harmony_v2_round1 import library_sources, load_source


def stage_two_evidence(evidence):
    """使用精确相同的录音证据按上一版策略复算，不执行声学分析。"""
    old = deepcopy(evidence)
    old.pop('technique_policy_version', None)
    del old['pure_strum_policy_version']
    policy = {k:old[k] for k in ('voice_policy_version','drums_available','drums','finger_policy_version')}
    old['digest'] = _digest([old['input_binding_digest'],old['gate'],old['melody'],policy])
    return old


def prepare(path):
    p,route = load_source(path)
    voice = p['accepted_vocal_project']
    native = voice['timing'].get('measure_timeline',[])
    if p.get('instrumental_arrangement_v2',{}).get('pure_strum_policy_version') in (3,4):
        return p,route,dict(source_dir=None,repeat_plan=route,offline_replay=True,
                            bound_evidence=p['instrumental_arrangement_v2']['replay']['evidence']),None
    p['shared_analysis'] = refresh_shared(p['shared_analysis'],voice,print_cache_dirs(path.parent))
    harmonic = replay_evidence(p['shared_analysis'],voice)
    project_score(p)
    apply_decisions(p)
    options = dict(source_dir=path.parent,voice_policy_version='3.2',
                   repeat_plan={**(route or {}),'instrumental_source_timeline':native})
    return p,route,options,harmonic


def in_section(n,s):
    return s['start_tick']<=n['start_tick']<s['end_tick']


def verify_actions(p):
    g = p['arrangements']['guitar']
    report = p['instrumental_arrangement_v2']
    gate = report['replay']['evidence']['gate']
    _verify_final_attacks(p,report)
    assert validate_effective_bindings(g)['valid']
    assert validate_finger_continuity(g,p['accepted_vocal_project'])['valid']
    chords = {e['chord_id']:(b,e) for b in p['harmony_v2']['measures'] for e in b['events']}
    played = {n['id']:n for n in performance_notes(g)}
    last = 0
    result = []
    for e in g['default_pattern_actions']:
        t = e['start_tick']
        assert last<=t
        last = t+e['action_span_ticks']
        if e['pattern_id']!=PATTERN:
            continue
        b,h = chords[e['chord_id']]
        assert b['start_tick']+h['at']<=t<last<=b['start_tick']+h['end_at']
        grip = require_printed(h['shape_name'],[(i,h['frets'].get(str(i),-1)) for i in range(1,7)],t)
        assert h['grip_id']==grip['id']
        fingers = approved_fingering(grip)['fingers']
        if report.get('pure_strum_policy_version') in (3,4):
            order = sorted((int(s) for s,f in h['frets'].items() if f>=0),reverse=e['direction']=='down')
        else:
            order = sweep_strings(h['frets'],'DA' if e['direction']=='down' else 'UH')
        assert len(e['strings'])>=2 and order[:len(e['strings'])]==e['strings']
        for i,nid in enumerate(e['note_ids']):
            n = played[nid]
            tick,s = n['start_tick'],n['string']
            if report.get('pure_strum_policy_version') in (3,4):
                offset = 4*abs(s-e['strings'][0])
                logical = next(n for n in g['notes'] if n['id']==nid)
                assert last-t>=120 and logical['start_tick']==t and logical['end_tick']-t>=120
                assert tick==t+offset and n['end_tick']==logical['end_tick'] and n['end_tick']-tick>=120-offset
                assert last<=n['end_tick']<=b['start_tick']+h['end_at']
                assert any(in_section(n,r) and r['section_id']==e['section_id'] for r in gate['allowed_onset_intervals'])
            else:
                assert tick==t+4*i and n['end_tick']==last and last-tick>=120
            assert n['fret']==h['frets'][str(s)] and n['finger']==fingers.get(str(s),0)
            assert n['pitch_midi']==TUNING[s]+h['capo']+n['fret']
            assert any(in_section(n,r) and r['section_id']==e['section_id'] for r in gate['texture_onset_intervals'])
            assert not any(in_section(n,r) for k in ('rest','ringout','lead_opened') for r in gate.get(k+'_intervals',()))
            assert not any(t<z and a<last for a,z in report['pure_strum_protected'])
            assert not any(t<c['start_tick']<last for c in g['configuration'].get('capo_segments',()))
        result.append(dict(start_tick=t,end_tick=last,chord=h['sounding_name'],grip=h['shape_name'],
                           direction=e['direction'],strings=e['strings'],velocity=played[e['note_ids'][0]]['velocity']))
    return result


def inspect(song,path,base):
    p,route,options,harmonic = prepare(path)
    original = None if base else deepcopy(p)
    prepare_default_instrumentals(p,**options)
    g = p['arrangements']['guitar']
    report = p['instrumental_arrangement_v2']
    evidence = report['replay']['evidence']
    if report.get('pure_strum_policy_version') in (3,4):
        prior,_ = replay_final_project(p['shared_analysis'],p['accepted_vocal_project'],g)
        before = prior['arrangements']['guitar']
        leads = [dict(n,role='instrumental_melody') for n in report['pre_classification_leads']
                 if not n['frozen'] and any(s['section_id']==n['section_id'] for s in report['pure_strum_sections'])]
        old = dict(notes=before['notes']+leads,
                   actions=[e for e in before['default_pattern_actions'] if e['pattern_id']!=PATTERN])
    elif base:
        old = json.loads(base.read_bytes())
        assert old['song']==song
    else:
        prepare_default_instrumentals(original,**options,bound_evidence=stage_two_evidence(evidence))
        before = original['arrangements']['guitar']
        old = dict(notes=before['notes'],actions=before['default_pattern_actions'])
    actions = verify_actions(p)
    pure = report['pure_strum_sections']
    assert old['actions']==[e for e in g['default_pattern_actions'] if e.get('pattern_id')!=PATTERN]
    def kept(notes):
        return [n for n in notes if not any(in_section(n,s) for s in pure)]
    before,after = kept(old['notes']),kept(g['notes'])
    if before!=after:
        changed = [(n['id'],[k for k in set(n)|set(m) if n.get(k)!=m.get(k)]) for n,m in zip(before,after) if n!=m]
        raise ValueError(f'{song} 未替换区出现变化 {len(before)} / {len(after)} {changed[:4]}')
    all_sections = [s for s in p['shared_analysis']['sections'] if s['kind'] in ('intro','interlude','outro','instrumental')]
    details = []
    for s,d in zip(all_sections,report['pure_strum_diagnostics'],strict=True):
        assert (s['start_tick'],s['end_tick'])==(d['start_tick'],d['end_tick'])
        ns = [n for n in old['notes'] if in_section(n,s)]
        primary = [n for n in ns if n['role']=='instrumental_melody']
        row = dict(d,label=s.get('label',s['kind']),original_notes=len(ns),lead_count=len(primary),
                   accent_count=sum(bool(n.get('melody_accent')) for n in primary))
        local = [e for e in actions if in_section(e,s)]
        assert len(local)==row['strum_count']
        if local:
            approved, = [x for x in pure if x['section_id']==d['section_id']]
            row.update(actions=local,replaced_by_pure_strum=approved['replaced_by_pure_strum'])
            audit = {n['id']:n for n in row['replaced_by_pure_strum']}
            expected = {n['id']:n for n in primary if n['id'] not in report['protected_note_ids']}
            assert audit.keys()==expected.keys()
            for nid,n in expected.items():
                assert all(audit[nid][k]==n.get(k) for k in LEAD_FIELDS)
            assert all(n.get('source')=='instrumental_pure_strum' or n['id'] in report['protected_note_ids']
                       for n in g['notes'] if in_section(n,s))
        details.append(row)
    bind_print_voice(p,path,file_hash(path),path.parent/'guitar/repeat_plan.json',harmony_evidence=harmonic)
    with patch('instrumental_arrangement_v2.build_entry_gate',side_effect=AssertionError('重新门控')), \
         patch('instrumental_arrangement_v2.extract_melody',side_effect=AssertionError('重新提取')), \
         patch('harmonic_drum_adaptive.read_cached_feature',side_effect=AssertionError('读取缓存')):
        rebuilt,check = replay_final_project(p['shared_analysis'],p['accepted_vocal_project'],g)
        assert check['instrumental_arrangement_replayed']
        assert _digest(rebuilt['instrumental_arrangement_v2'])==_digest(report)
    return dict(song=song,sections=details,unchanged_notes=len(before),original_notes=len(old['notes']),
                final_notes=len(g['notes']),vocal_actions=len(old['actions']),offline=True,conflicts=0,invalid_bindings=0)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--baseline',type=Path,help='可选的修改前快照目录，缺省从入账证据复算旧版')
    parser.add_argument('--expect-intro',nargs='*',default=[],help='歌名或歌手=主音数/重音数')
    parser.add_argument('--expect-strum',nargs='*',default=[],help='必须有纯扫弦前奏的歌名或歌手')
    args = parser.parse_args()
    sources = library_sources()
    assert len(sources)==23 and __debug__
    expected = dict(setting.rsplit('=',1) for setting in args.expect_intro)
    required = set(args.expect_strum)
    for i,(song,path) in enumerate(sources.items()):
        result = inspect(song,path,args.baseline/f'{i:02}.json' if args.baseline else None)
        for title in song.split(' - '):
            if title in expected or title in required:
                intro, = [s for s in result['sections'] if s['kind']=='intro']
                if title in expected:
                    assert not intro['is_pure_strum'] and (intro['lead_count'],intro['accent_count']) == tuple(
                        map(int,expected.pop(title).split('/')))
                if title in required:
                    assert intro['is_pure_strum'] and intro['strum_count']>0
                    required.remove(title)
        print(json.dumps(result,ensure_ascii=False),flush=True)
        print(f"{i+1}/{len(sources)} {song} 通过",file=sys.stderr,flush=True)
    assert not expected and not required


if __name__=='__main__':
    main()
