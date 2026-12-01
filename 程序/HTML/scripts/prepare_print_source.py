"""旧版曲谱只读适配：沿用原反复方案，仅在新目录渲染排版用矢量图。"""
import argparse,json,sys,shutil,hashlib
from pathlib import Path
import xml.etree.ElementTree as ET
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'tools'))
from workspace_location import is_score_source

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--source',type=Path,required=True);p.add_argument('--output',type=Path,required=True);p.add_argument('--layout-only',action='store_true');p.add_argument('--saved-layout',type=Path);a=p.parse_args()
    source=a.source.resolve();output=a.output.resolve()
    assert is_score_source(source, ROOT) and output.is_relative_to(ROOT/'HTML/runtime') and not output.exists()
    project_path=source/'project.json';digest=hashlib.sha256(project_path.read_bytes()).hexdigest()
    project=json.loads(project_path.read_text(encoding='utf-8'))
    from listening_meter_projection import project_score
    from listening_score_decisions import apply_decisions
    revised = project_score(project)
    revised = apply_decisions(project) or revised
    from guitar_pop_arrangement import arrange as arrange_pop_chords
    form=project.get('guitar_performance_edition')
    old_mixed=bool(form and form.get('shared_original_picking')==1)
    old_plan_path=source/'guitar/repeat_plan.json'
    old_plan=json.loads(old_plan_path.read_bytes()) if old_plan_path.is_file() else {}
    if revised and old_plan.get('blocks'):
        from frozen_phrase_reading import written_out_plan
        from guitar_variable_repeat import measure_timeline
        if len(measure_timeline(project)) != len(old_plan.get('actual_measure_timeline', [])):
            from listening_meter_groups import rebuild_route
            old_plan=rebuild_route(project,old_plan)
    has_variants=any(g.get('variant_bars') for g in old_plan.get('repeat_groups',[]))
    try_new=not form and not project.get('right_hand_selection') and 'saved' not in source.parts
    if not a.layout_only and (old_mixed or try_new):
        from guitar_performing_score import build
        form=build(project)
        if try_new and form and form.get('groups'):
            from sung_phrase_returns import whole_phrase_candidates
            from guitar_variable_repeat import measure_timeline
            from guitar_repeat_readability import select_candidates
            bars=measure_timeline(project)
            whole=select_candidates(whole_phrase_candidates(project,bars),len(bars))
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
            return
    if not a.layout_only:
        from guitar_voice_reduction import require_voice_plan
        require_voice_plan(project['shared_analysis'],project['accepted_vocal_project'],project['arrangements']['guitar'])
    elif not old_plan.get('blocks'):
        raise ValueError('排版需要已保存的小节路线。')
    from guitar_variable_repeat import measure_timeline
    from export_timing_revision import render_row,svg_node,NS
    from guitar_repeat_marks import marker_specs,draw_annotations
    from guitar_repeat_score import draw_marker
    from guitar_repeat_variants import append_variant_tabs
    if not a.layout_only and (has_variants or not form):
        from guitar_variable_repeat import build_repeat_plan
        plan=build_repeat_plan(project)
    else:
        plan=old_plan
    if a.saved_layout:
        archive=a.saved_layout.resolve()
        if not a.layout_only or form:
            raise ValueError('沿用已印反复只适用于现有分段工程的纯排版。')
        revised=arrange_pop_chords(project) or revised
        if json.loads((archive/'project.json').read_bytes())!=json.loads(json.dumps(project)):
            raise ValueError('当前演奏工程与已印版不同，不能沿用其反复路线。')
        plan=json.loads((archive/'guitar/repeat_plan.json').read_bytes())
        if plan.get('actual_measure_timeline')!=json.loads(json.dumps(measure_timeline(project))):
            raise ValueError('已印路线的小节时序与当前工程不符。')
    elif a.layout_only and not form:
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
    revised = arrange_pop_chords(project) or revised
    timeline=measure_timeline(project);plan['actual_measure_timeline']=timeline
    rows=output/'guitar/rows';rows.mkdir(parents=True)
    if revised or old_mixed:
        (output/'project.json').write_text(json.dumps(project,ensure_ascii=False),'utf8')
    else:
        shutil.copyfile(project_path,output/'project.json')
    (output/'guitar/repeat_plan.json').write_text(json.dumps(plan,ensure_ascii=False),encoding='utf-8')
    (output/'guitar/score.html').write_text('<!doctype html><title>只读排版数据</title>',encoding='utf-8')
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
        (rows/f'repeat_{index:03}.svg').write_text(ET.tostring(outer,encoding='unicode'),encoding='utf-8')
    assert hashlib.sha256(project_path.read_bytes()).hexdigest()==digest
    print(json.dumps({'survey_chord_arrangement':bool(project.get('guitar_pop_arrangement')),'original_repeat_plan_preserved':plan == old_plan,'source_project_sha256':digest,'rows':len(plan['blocks'])}))
if __name__=='__main__':main()
