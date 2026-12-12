"""从已绑定的演奏工程和路线重画过期的六线谱，不改动输入工程。"""
from collections import Counter
from platform_runtime import MODEL_PYTHON
from pathlib import Path
import json,os,shutil,subprocess,uuid
import xml.etree.ElementTree as ET
HTML=Path(__file__).resolve().parents[1];ROOT=HTML.parent;NS='{http://www.w3.org/2000/svg}'

def notation_source(source,output,project):
    from guitar_repeat_variants import block_variants, svg_variant_addresses, variant_address

    from guitar_performance_actions import swept_note_ids_effective, effective_techniques
    from guitar_technique_notation import printed_techniques, read_visible_techniques
    from guitar_repeat_variants import printed_measure_sources
    guitar=project['arrangements']['guitar']
    swept=swept_note_ids_effective(guitar)
    techniques=effective_techniques(guitar)
    plan_path=source/'guitar/repeat_plan.json'
    plan=json.loads(plan_path.read_bytes())
    has_variants=any(g.get('variant_bars') for g in plan.get('repeat_groups', ()))
    if not swept and not has_variants and not techniques:return source,False
    seen=Counter()
    legacy = False
    paths = sorted((source/'guitar/rows').glob('repeat_*.svg'))
    for index, path in enumerate(paths):
        root = ET.parse(path).getroot()
        if has_variants and index < len(plan['blocks']):
            expected = Counter(map(variant_address, block_variants(plan, plan['blocks'][index])))
            if svg_variant_addresses(root) != expected:
                legacy = True
                break
        if techniques:
            ids,errors=read_visible_techniques(root,guitar)
            seen.update(ids)
            if errors:legacy=True
        if not swept:
            continue
        for e in root.iter():
            if e.get('data-action-kind')=='strum' and (e.find(NS+"line[@class='strum-shaft']") is None or e.find(NS+'text') is not None):legacy=True
            if e.get('data-sustain-note-id') in swept:legacy=True
            if e.get('data-note-id') in swept and e.get('data-continuation')!='true':legacy=True
    if has_variants and len(paths) != len(plan['blocks']):
        legacy = True
    if techniques:
        wanted=printed_techniques(guitar,plan['actual_measure_timeline'],printed_measure_sources(plan))
        if seen != Counter(t['id'] for t in wanted):legacy=True
    if not legacy:return source,False
    python=MODEL_PYTHON
    if not python.is_file():raise ValueError('旧六线谱需要主项目环境进行只读记谱更新，请先准备主环境。')
    destination=output/'notation_source'
    if not destination.resolve().is_relative_to(HTML/'runtime'):destination=HTML/'runtime/notation_adaptations'/uuid.uuid4().hex
    env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1','PYTHONIOENCODING':'utf-8'}
    new_guitar = destination/'guitar'
    new_guitar.mkdir(parents=True)
    shutil.copyfile(source/'project.json',destination/'project.json')
    shutil.copyfile(plan_path,new_guitar/'repeat_plan.json')
    score = source/'guitar/score.html'
    if score.is_file():
        shutil.copyfile(score,new_guitar/'score.html')
    else:
        (new_guitar/'score.html').write_text('<meta charset="utf-8"><title>吉他六线谱</title>',encoding='utf-8')
    draw = """import json, runpy, sys
from pathlib import Path
directory = Path(sys.argv[2])
project = json.loads((directory / 'project.json').read_bytes())
plan = json.loads((directory / 'guitar/repeat_plan.json').read_bytes())
runpy.run_path(sys.argv[1])['draw_saved_route'](project, plan, directory)
"""
    with (output/'evidence/notation_adapter.log').open('w',encoding='utf-8') as log:
        subprocess.run([str(python),'-B','-X','utf8','-c',draw,str(HTML/'scripts/prepare_print_source.py'),str(destination)],
                       cwd=HTML,env=env,stdout=log,stderr=subprocess.STDOUT,check=True,timeout=600,
                       creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
    assert (destination/'project.json').read_bytes()==(source/'project.json').read_bytes(),'记谱更新改变源工程。'
    return destination,True
