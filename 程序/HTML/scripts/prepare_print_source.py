"""旧版曲谱只读适配：沿用原反复方案，仅在新目录渲染排版用矢量图。"""
import argparse,json,sys,shutil,hashlib
from pathlib import Path
import xml.etree.ElementTree as ET
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'tools'))
from workspace_location import is_score_source, local_path, workspace_root


# printing.jobs 已把本文件纳入印谱缓存键。下列模块更新时同步修改摘要。
STRUM_MODULES = ('accompaniment_policy','vocal_guitar_strum_evidence','default_guitar_song_plan_v21',
                 'default_guitar_song_plan_v22','guitar_strum_continuity','default_guitar_windows_v22',
                 'instrumental_pure_strum_v2',
                 'strum_transcription_evidence','strum_transcription_solver','strum_effective_gate','strum_interlude_v37',
                 'accompaniment_observations_v38',
                 'vocal_cleanup_v38',
                 'accompaniment_plan_v38','accompaniment_plan_v39','accompaniment_plan_v310',
                 'default_guitar_song_plan_v24','default_guitar_song_plan_v25','default_guitar_song_plan_v26',
                 'accompaniment_observations_v311','accompaniment_plan_v311','accompaniment_phrase_recovery',
                 'guitar_phrase_correspondence','guitar_articulation_evidence','default_guitar_song_plan_v27',
                 'accompaniment_plan_v312','default_guitar_song_plan_v28',
                 'guitar_harmony_coverage','guitar_source_bass_acceptance',
                 'guitar_readable_arrangement','guitar_capo',
                 'instrumental_techniques','guitar_finger_continuity','guitar_technique_notation',
                 'measure_row_policy',
                 'instrumental_pure_strum_v4',
                 'guitar_instrumental_expression',
                 'accompaniment_rebar',
                 'reviewed_bar_boundaries',
                 'piano_v2_notation',
                 '../desktop/prepare_vocal_print',
                 '../desktop/print_score',
                 'harmony_v2_guitar',
                 'score_follow_render','score_follow_sources','score_follow_schema',
                 'guitar_repeat_score',
                 'accompaniment_export',
                 'export_timing_revision',
                 'right_hand_audition',
                 'instrumental_pure_strum_v3','default_guitar_song_plan_v23','source_accompaniment_quality',
                 'piano_original_v38','piano_v2_form','piano_v2_patterns','piano_v2_fingering','piano_v2_validate','piano_v2_pedal','piano_v2_voicing','instrumental_fingerstyle_v2',
                 'piano_v2_source','piano_v2_arrange','piano_v2_stage',
                 'audit_piano_v2','piano_v2_audio','../desktop/pdf_delivery',
                 'default_guitar_realization','instrumental_arrangement_v2','instrumental_rhythm_v2',
                 'instrumental_finalization_v2','guitar_pattern_performance','printed_guitar_baseline',
                 'score_audio_delivery','guitar_performance_actions','guitar_pattern_selection',
                 'guitar_strum_notation','guitar_rhythm_beams','instrumental_entry_gate',
                 'instrumental_pure_strum','polyphonic_ir_v3','voice_decomposition_v3',
                 'guitar_variable_repeat','guitar_performing_score','shared_original_picking')
STRUM_CODE_SHA256 = 'ea9a3eb532e69a002a97a1c88fb78416969068690e7cdabe1b7663637a60f9f6'


def verify_strum_code():
    raw = b''.join((ROOT/'tools'/(name+'.py')).read_bytes().replace(b'\r\n',b'\n') for name in STRUM_MODULES)
    if hashlib.sha256(raw).hexdigest() != STRUM_CODE_SHA256:
        raise ValueError('演唱扫弦或策略代码已变化，请同步印谱缓存摘要')


def prepare_default_print(project, source, project_path, digest, old_plan_path, old_plan, original_bars,
                          timing_before, editable_score, harmony_evidence):
    from accompaniment_policy import KEY, uses_vocal_strum, voice_for, is_vocal_right_hand, uses_shared_plan, uses_transcribed_strum
    from instrumental_finalization_v2 import bind_print_voice, require_project_policy
    from instrumental_rhythm_v2 import prepare_default_instrumentals
    report = project.get('instrumental_arrangement_v2', {})
    evidence = report.get('replay',{}).get('evidence')
    accompaniment = (evidence or {}).get(KEY)
    guitar = project['arrangements']['guitar']
    prior = guitar.get('instrumental_voice_replay',{})
    if report.get(KEY) != accompaniment or prior.get('instrumental_evidence',{}).get(KEY,accompaniment) != accompaniment:
        raise ValueError('印谱输入与原伴奏策略不一致')
    acoustic = accompaniment is not None and uses_vocal_strum(accompaniment)
    changed = timing_before != project['accepted_vocal_project'].get('timing')
    if acoustic or 'vocal_strum_evidence' in prior or is_vocal_right_hand(guitar.get('default_right_hand_policy_version')):
        verify_strum_code()
        if uses_shared_plan(accompaniment) and changed:
            from copy import deepcopy
            from vocal_cleanup_v38 import predecessor
            from source_timing_revision import rebuild_events
            raw = project_path.read_bytes()
            if hashlib.sha256(raw).hexdigest()!=digest:
                raise ValueError('重投影前的演奏工程已变化')
            original = json.loads(raw)
            require_project_policy(original,accompaniment)
            if original['arrangements']['guitar']['instrumental_voice_replay']!=prior:
                raise ValueError('重投影前驱与本次协议不符')
            base = deepcopy(predecessor(original['accepted_vocal_project']))
            current = project['accepted_vocal_project']
            base['timing'] = deepcopy(current['timing'])
            for k in ('measure_count','total_ticks','bar_ticks'):
                base['statistics'][k] = current['statistics'][k]
            if 'tempo_events' in current:
                base['tempo_events'] = deepcopy(current['tempo_events'])
            rebuild_events(base,base['timing']['measure_timeline'])
            project['accepted_vocal_project'] = base
        else:
            require_project_policy(project,accompaniment)
            if uses_shared_plan(accompaniment):
                from instrumental_finalization_v2 import replay_final_project
                replay_final_project(project['shared_analysis'],project['accepted_vocal_project'],guitar)
                return
    version = (voice_for(accompaniment) if accompaniment is not None else
               ({} if changed else evidence or {}).get('voice_policy_version','3.1' if editable_score else '3.2'))
    if changed and not uses_transcribed_strum(accompaniment):
        # 空器乐报告没有依赖旧拍位的主奏和门控区间，沿用已核验的原始缓存绑定。
        from instrumental_arrangement_v2 import KINDS
        if (not acoustic or evidence['melody']['polyphonic_ir']['sections']
                or any(s['kind'] in KINDS for s in project['shared_analysis'].get('sections',()))):
            evidence = None
    projected = None
    if changed and uses_transcribed_strum(accompaniment):
        from copy import deepcopy
        # 保存已确认的新拍轴，离线无需再次访问听审决定或原任务目录。
        seed = deepcopy(project)
        seed['arrangements']['guitar'].pop('instrumental_voice_replay',None)
        projected = (seed,{**old_plan,'instrumental_source_timeline':original_bars})
    vocal = prepare_default_instrumentals(project, source_dir=source, bound_evidence=evidence,
                                         voice_policy_version=version, accompaniment_policy_version=accompaniment,
                                         vocal_strum_evidence=prior.get('vocal_strum_evidence'),
                                         reproject_bars=changed,
                                         repeat_plan={**old_plan,'instrumental_source_timeline':original_bars})
    if project.get('instrumental_arrangement_v2'):
        bind_print_voice(project,project_path,digest,old_plan_path,harmony_evidence=harmony_evidence,
                         vocal_strum_evidence=vocal,reprojected=changed,projected_seed=projected)


def retained_performance_groups(previous, old_bars, bars):
    """Keep the same performance intervals when listening review has moved a bar number."""
    positions = {(b['start_tick'],b['end_tick']):i for i,b in enumerate(bars)}
    mapped = [positions.get((b['start_tick'],b['end_tick'])) for b in old_bars]
    result = []
    for group in previous:
        starts, length = group['starts'], group['length']
        if not starts or min(starts)<0 or max(starts)+length>len(mapped):
            continue
        run, new_starts = 0, []
        for offset in range(length+1):
            points = [mapped[s+offset] for s in starts] if offset<length else []
            continues = points and None not in points and (not run or
                        all(p==s+run for p,s in zip(points,new_starts)))
            if not continues:
                if run>=8:
                    result.append(dict(group,starts=new_starts,length=run))
                run=0
            if points and None not in points:
                if not run:
                    new_starts=points
                run+=1
    return result


def _fresh_route(project):
    from accompaniment_policy import uses_transcribed_strum

    plan = project['arrangements']['guitar'].get('default_right_hand_plan',{})
    return uses_transcribed_strum(plan.get('policy_version')) or plan.get('continuity_evidence',{}).get('qualified',False)


def default_reading_route(project, old_plan, previous_groups=(), excluded=()):
    """Both print modes select from the same verified route candidates."""
    from guitar_performing_score import build
    from frozen_phrase_reading import frozen_plan
    from guitar_variable_repeat import build_repeat_plan

    if _fresh_route(project):
        previous_groups,old_plan = (),{}
    form = build(project, candidate_groups=previous_groups)
    groups = form['picking_sections'] if form else previous_groups
    base = old_plan if old_plan.get('blocks') else build_repeat_plan(project)
    plan = frozen_plan(project, base, excluded=excluded, performance_groups=groups)
    if form and form['groups']:
        saved = sum(g['length']*(len(g['starts'])-1) for g in form['groups'])
        forbidden = any((a+1,b+1,g['length']) in excluded for g in form['groups']
                        for a in g['starts'] for b in g['starts'] if a<b)
        if not forbidden and saved >= plan['saved_bars']:
            return form, None
    return None, plan


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--source',type=Path,required=True);p.add_argument('--output',type=Path,required=True);p.add_argument('--layout-only',action='store_true');p.add_argument('--saved-layout',type=Path);a=p.parse_args()
    source=a.source.resolve();output=a.output.resolve()
    assert is_score_source(source, ROOT) and output.is_relative_to(ROOT/'HTML/runtime') and not output.exists()
    project_path=source/'project.json'
    raw=project_path.read_bytes();digest=hashlib.sha256(raw).hexdigest()
    project=json.loads(raw)
    previous=project.get('guitar_performance_edition') or {}
    previous_groups=previous.get('groups',[])
    if previous_groups:
        from guitar_song_form import source_digest
        from guitar_variable_repeat import measure_timeline
        previous_groups=previous_groups if previous.get('source')==source_digest(project) else []
        previous_bars=measure_timeline(project)
    from guitar_pattern_selection import has_selection, require_selection, source_project
    selected=has_selection(project)
    removed_form=False
    if selected:
        from revise_guitar_selection import validate_parent, verify_sources
        parent=source_project(project)
        parent_path=Path(local_path(project['right_hand_selection_source']['project'])).resolve()
        validate_parent(parent,parent_path)
        verify_sources(parent)
        require_selection(project)
        if parent.get('printed_default_source'):
            from printed_guitar_baseline import save_print_input
            if a.saved_layout:
                raise ValueError('当前默认谱的右手候选须沿用已绑定的反复路线。')
            if (project.get('printed_default_source') != parent['printed_default_source']
                    or project.get('harmony_v2') != parent.get('harmony_v2')):
                raise ValueError('右手候选的正式谱绑定或和弦表已改变。')
            save_print_input(project,parent_path.parents[1],output)
            assert hashlib.sha256(project_path.read_bytes()).hexdigest()==digest
            return
        from guitar_source_bass_acceptance import require_changed_bass_source
        require_changed_bass_source(project,project.get('guitar_source_bass_acceptance'))
        # 此旧版保存的是原吉他伴奏的独立演奏表。选择右手后须按已验收的新动作建立反复路线。
        removed_form=project.pop('guitar_performance_edition',None) is not None
    from listening_meter_projection import project_score
    from listening_score_decisions import apply_decisions
    default_harmony = not selected and not a.saved_layout and bool(project.get('accepted_vocal_project'))
    harmony_evidence = None
    if default_harmony:
        from accompaniment_policy import uses_transcribed_strum
        from harmonic_drum_adaptive import print_cache_dirs, refresh_shared, replay_evidence
        vocal = project['accepted_vocal_project']
        editable_score = source.name == 'score' and source.is_relative_to(workspace_root(ROOT)/'可编辑工程')
        if not uses_transcribed_strum(project.get('instrumental_arrangement_v2',{}).get('accompaniment_policy_version')):
            project['shared_analysis'] = refresh_shared(project['shared_analysis'], vocal, print_cache_dirs(source),
                                                        require_inputs=editable_score)
        harmony_evidence = replay_evidence(project['shared_analysis'], vocal)
    from copy import deepcopy
    timing_before = deepcopy((project.get('accepted_vocal_project') or {}).get('timing'))
    original_bars=(project.get('accepted_vocal_project') or {}).get('timing',{}).get('measure_timeline',[])
    revised = project_score(project)
    revised = apply_decisions(project) or revised
    old_plan_path=source/'guitar/repeat_plan.json'
    old_plan=json.loads(old_plan_path.read_bytes()) if old_plan_path.is_file() else {}
    if default_harmony:
        prepare_default_print(project,source,project_path,digest,old_plan_path,old_plan,original_bars,
                              timing_before,editable_score,harmony_evidence)
        if _fresh_route(project):
            previous_groups,old_plan = (),{}
        if previous_groups:
            previous_groups=retained_performance_groups(previous_groups,previous_bars,measure_timeline(project))
        revised = True
    # The editor verifies hashes of both prepared files, including the reading route.
    # Use the same saved route (or the same freshly built one) for both default editions.
    use_saved_route = a.layout_only and not default_harmony
    from approved_guitar_arrangement import apply as arrange_pop_chords
    if selected:
        from approved_guitar_grips import approved, chord_key
        from guitar_print_guides import chart_library
        library=approved()
        seen=set()
        while library is not None:
            # 改过唱段指型或和弦后，间奏继承的提示图也会重新选取。
            grips=chart_library(project)['grips'].values()
            remaining=frozenset((chord_key(g['name']),tuple(g['frets'].get(s,-1) for s in range(6,0,-1))) for g in grips)
            missing=frozenset((k,f) for k,f in remaining if f not in library.get(k,{}))
            if not missing:break
            if missing in seen:raise ValueError('保留原奏段仍含未获选的左手指型：'+str(sorted(missing)))
            seen.add(missing)
            project.pop('approved_grip_revision',None)
            revised=arrange_pop_chords(project) or revised
    form=project.get('guitar_performance_edition')
    old_mixed=bool(form and form.get('shared_original_picking')==1)
    if revised and (not selected or a.layout_only) and old_plan.get('blocks'):
        from frozen_phrase_reading import written_out_plan
        from guitar_variable_repeat import measure_timeline
        if len(measure_timeline(project)) != len(old_plan.get('actual_measure_timeline', [])):
            from listening_meter_groups import rebuild_route
            old_plan=rebuild_route(project,old_plan)
    has_variants=any(g.get('variant_bars') for g in old_plan.get('repeat_groups',[]))
    try_new=not form and not project.get('right_hand_selection') and 'saved' not in source.parts
    default_plan = None
    if default_harmony:
        from frozen_phrase_reading import written_out_plan
        choice_path = source/'guitar/print_order.json'
        choice = json.loads(choice_path.read_bytes()) if choice_path.is_file() else {}
        if (not _fresh_route(project) and choice.get('order')=='written_out' and choice.get('project_sha256')==digest
                and old_plan_path.is_file() and choice.get('repeat_plan_sha256')==hashlib.sha256(old_plan_path.read_bytes()).hexdigest()):
            form,default_plan = None,written_out_plan(project,old_plan)
        else:
            form,default_plan = default_reading_route(project,old_plan,previous_groups)
        if form:
            project['guitar_performance_edition']=form
        else:
            project.pop('guitar_performance_edition',None)
    elif not use_saved_route and (old_mixed or try_new):
        from guitar_performing_score import build
        form=build(project)
        if try_new and form and form.get('groups'):
            from sung_phrase_returns import whole_phrase_candidates
            from guitar_variable_repeat import measure_timeline
            from guitar_repeat_readability import select_candidates
            bars=measure_timeline(project)
            from frozen_phrase_reading import reconcile_harmony_candidates
            whole=select_candidates(reconcile_harmony_candidates(project,bars,whole_phrase_candidates(project,bars)),len(bars))
            combined=sum(c['length'] for c in whole)
            already=sum(g['length']*(len(g['starts'])-1) for g in form['groups'])
            if combined>already:
                form=None
        if try_new and form and not form.get('groups') and not has_variants:
            form=None
        if form:
            project['guitar_performance_edition']=form
        else:
            project.pop('guitar_performance_edition',None)
    if form and form.get('version')==1:
        from guitar_song_form import source_digest
        if form['source']==source_digest(project):
            from guitar_variable_repeat import measure_timeline
            sys.path.insert(0,str(ROOT/'HTML'))
            from printing.performance_voice import original_layers
            revised = arrange_pop_chords(project) or revised
            bars=measure_timeline(project)
            (output/'guitar').mkdir(parents=True)
            if revised or old_mixed or try_new:
                (output/'project.json').write_text(json.dumps(project,ensure_ascii=False),'utf8')
            else:
                shutil.copyfile(project_path,output/'project.json')
            (output/'performance_voice.json').write_text(json.dumps(original_layers(project,bars),ensure_ascii=False),'utf8')
            (output/'guitar/repeat_plan.json').write_text(json.dumps(
                  {'actual_measure_timeline':bars},ensure_ascii=False),'utf8')
            assert hashlib.sha256(project_path.read_bytes()).hexdigest()==digest
            return
    if not default_harmony and not use_saved_route and not selected:
        from guitar_voice_reduction import require_voice_plan
        require_voice_plan(project['shared_analysis'],project['accepted_vocal_project'],project['arrangements']['guitar'])
    elif use_saved_route and not old_plan.get('blocks'):
        raise ValueError('排版需要已保存的小节路线。')
    from guitar_variable_repeat import measure_timeline
    from export_timing_revision import render_row,svg_node,NS
    from guitar_repeat_marks import marker_specs,draw_annotations
    from guitar_repeat_score import draw_marker
    from guitar_repeat_variants import append_variant_tabs
    if default_plan is not None:
        plan=default_plan
    elif not use_saved_route and (has_variants or not form):
        from guitar_variable_repeat import build_repeat_plan
        plan=build_repeat_plan(project)
    else:
        plan=old_plan
    if a.saved_layout:
        archive=a.saved_layout.resolve()
        if not a.layout_only or form:
            raise ValueError('沿用已印反复只适用于现有分段工程的纯排版。')
        if not selected:
            revised=arrange_pop_chords(project) or revised
        if json.loads((archive/'project.json').read_bytes())!=json.loads(json.dumps(project)):
            raise ValueError('当前演奏工程与已印版不同，不能沿用其反复路线。')
        plan=json.loads((archive/'guitar/repeat_plan.json').read_bytes())
        if plan.get('actual_measure_timeline')!=json.loads(json.dumps(measure_timeline(project))):
            raise ValueError('已印路线的小节时序与当前工程不符。')
    elif use_saved_route and not form:
        from frozen_phrase_reading import frozen_plan, written_out_plan
        choice_path = source / 'guitar/print_order.json'
        choice = json.loads(choice_path.read_bytes()) if choice_path.is_file() else {}
        if (choice.get('order') == 'written_out' and choice.get('project_sha256') == digest
                and choice.get('repeat_plan_sha256') == hashlib.sha256(old_plan_path.read_bytes()).hexdigest()):
            # The saved choice refers to the particular signs shown in that PDF.
            # A longer returning verse/chorus is a different reading route.
            excluded={(g['canonical_first'],g['second_first'],g['length_bars']) for g in old_plan['repeat_groups']}
            plan = frozen_plan(project, written_out_plan(project,old_plan), excluded=excluded)
        else:
            plan = frozen_plan(project, plan)
    if not selected:
        revised = arrange_pop_chords(project) or revised
    timeline=measure_timeline(project);plan['actual_measure_timeline']=timeline
    if default_plan is not None:
        plan['prepared_harmony_digest']=project['harmony_v2']['digest']
    rows=output/'guitar/rows';rows.mkdir(parents=True)
    if revised or old_mixed or removed_form:
        (output/'project.json').write_text(json.dumps(project,ensure_ascii=False),'utf8')
    else:
        shutil.copyfile(project_path,output/'project.json')
    (output/'guitar/repeat_plan.json').write_text(json.dumps(plan,ensure_ascii=False),encoding='utf-8')
    (output/'guitar/score.html').write_text('<!doctype html><title>只读排版数据</title>',encoding='utf-8')
    draw_saved_route(project,plan,output)
    assert hashlib.sha256(project_path.read_bytes()).hexdigest()==digest
    print(json.dumps({'survey_chord_arrangement':bool(project.get('guitar_pop_arrangement')),'original_repeat_plan_preserved':plan == old_plan,'source_project_sha256':digest,'rows':len(plan['blocks'])}))


def draw_saved_route(project, plan, output):
    from export_timing_revision import render_row,svg_node,NS
    from guitar_repeat_marks import marker_specs,draw_annotations
    from guitar_repeat_score import draw_marker
    from guitar_repeat_variants import append_variant_tabs
    timeline=plan['actual_measure_timeline']
    rows=output/'guitar/rows'
    rows.mkdir(parents=True,exist_ok=True)
    specs=marker_specs(plan)
    for index,block in enumerate(plan['blocks'],1):
        first,last=block['canonical_first'],block['canonical_last']
        layers=[timeline[o['first']-1:o['last']] for o in block['occurrences']]
        raw=ET.fromstring(render_row(project,timeline[first-1:last],True,vocal_measures=layers))
        from guitar_strum_notation import read_visible_strums
        _,errors=read_visible_strums(raw,project['arrangements']['guitar'])
        if errors:raise ValueError('只读重画后的实际扫弦箭头无效：'+str(errors[:3]))
        width=float(raw.get('width'));height=float(raw.get('height'))+(70 if specs.get(block['id']) else 0)
        outer=ET.Element(NS+'svg',{'width':str(width),'height':str(height),'viewBox':f'0 0 {width:g} {height:g}'})
        wrapper=svg_node(outer,'g',**{'class':'repeat-block','data-block-id':block['id'],'height':height})
        body=svg_node(wrapper,'g',transform='translate(0,40)' if specs.get(block['id']) else 'translate(0,0)')
        for child in raw:
            if child.tag!=NS+'rect':body.append(child)
        draw_annotations(wrapper,specs.get(block['id'],[]),draw_marker)
        append_variant_tabs(outer,wrapper,project,plan,block,render_row,timeline)
        for action in outer.iter(NS+'g'):
            if action.get('data-action-kind') in ('pinch','air','hold','stop'):
                for label in action.findall(NS+"text[@y='322']"):
                    label.set('y','307')
        (rows/f'repeat_{index:03}.svg').write_text(ET.tostring(outer,encoding='unicode'),encoding='utf-8')
if __name__=='__main__':main()
