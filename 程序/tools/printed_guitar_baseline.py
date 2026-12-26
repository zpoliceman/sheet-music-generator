"""从已核对的默认吉他谱读取每一遍实际使用的指型与六线谱。"""
from pathlib import Path
from xml.etree import ElementTree as ET
import hashlib
import json

from approved_guitar_grips import require_printed
from guitar_capo import capo_at
from guitar_performance_actions import display_layers, performance_layers, relative_rows


def file_hash(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def shared_choices(source, bars, assignments, eligible):
    """一个印刷小节使用同一份动作。长循环也按所选区间的相位展开。"""
    from collections import defaultdict
    families = defaultdict(list)
    for number, printed in enumerate(source['printed'], 1):
        families[printed].append(number)
    recipes = {}
    for block, choice in assignments:
        if not choice:
            continue
        for m in block['measures']:
            if m not in eligible:
                continue
            cycle = choice['cycle_ticks']
            phase = 0 if cycle <= 1920 else (bars[m-1]['start_tick'] - block['start_tick']) % cycle
            printed = source['printed'][m-1]
            if printed in recipes and recipes[printed] != (choice,phase):
                raise ValueError(f'共用第 {printed} 格的各遍指定了不同的弹法或循环起点')
            recipes[printed] = (choice,phase)
    selected, result = set(), []
    for printed, (choice, phase) in recipes.items():
        visits = families[printed]
        if not all(v in eligible for v in visits):
            continue
        for m in visits:
            bar = bars[m-1]
            selected.add(m)
            result.append(({'id':f'printed_{printed}_visit_{m}', 'measures':[m],
                            'start_tick':bar['start_tick']-phase, 'end_tick':bar['end_tick']}, choice))
    return result, selected


GUITAR_PDF_ROLES = ('吉他弹唱谱', '吉他伴奏谱')


def guitar_pdf_names(song):
    return tuple(f'{song}_{role}.pdf' for role in GUITAR_PDF_ROLES) + ('吉他伴奏谱.pdf',)


def song_guitar_pdf(song_dir, song):
    names = guitar_pdf_names(song)
    for name in names[:len(GUITAR_PDF_ROLES)]:
        named = song_dir / name
        if named.is_file():
            return named
    if song_dir.is_dir():
        for role in GUITAR_PDF_ROLES:
            matches = sorted(song_dir.glob(f'*_{role}.pdf'))
            if matches:
                return matches[0]
    legacy = song_dir / names[-1]
    if legacy.is_file():
        return legacy
    return None


def published_pdf(program, song):
    for folder in ('成品乐谱/服务器回传/乐谱', '主机回传/乐谱'):
        path = song_guitar_pdf(program.parent / folder / song, song)
        if path is not None:
            return path
    raise ValueError(f'找不到《{song}》的当前正式吉他谱')


def default_pdf_for_record(program, directory, record):
    current=published_pdf(program,record['song'])
    latest=file_hash(current)
    saved=directory/'网页保存记录'/(latest+'.json')
    original=directory/'已发布默认谱.pdf'
    if saved.is_file() and read(saved)=={'published':record['default_pdf_sha256'],'saved':latest}:
        if original.is_file() and file_hash(original)==record['default_pdf_sha256']:
            return original
    return current


def full_editor_page(project):
    from guitar_pattern_live_score import render_live_score
    return '<!doctype html><html><meta charset="utf-8"><body><main>'+render_live_score(project)+'</main></body></html>'


def changed_hand_path(candidate, parent):
    """默认谱本身过不了全曲手位检查时，逐段检查改动及两端原奏的衔接。"""
    from guitar_grip_policy import grip_position_path
    from guitar_variable_repeat import measure_timeline
    voice=parent['accepted_vocal_project']
    guitar=candidate['arrangements']['guitar']
    def check(view):
        from accompaniment_analysis import SongClock
        from accompaniment_arrange import validate_playability
        path=grip_position_path(view,voice)
        if not path['valid']:
            return path
        mechanical=validate_playability({**view,'hand_positions':path['positions']},SongClock(voice))
        if not mechanical['valid']:
            reason,_,at=mechanical['errors'][0].rpartition(':')
            if not at.isdigit():
                raise ValueError('六线谱音符与默认谱的演奏范围不符 '+mechanical['errors'][0])
            return {'valid':False,'tick':int(at),'reason':reason,'errors':mechanical['errors']}
        return path
    tested=check(guitar)
    if tested['valid'] or not parent.get('printed_default_source'):
        return tested
    old=check(parent['arrangements']['guitar'])
    if old['valid']:
        return tested
    bars=measure_timeline(parent)
    changed=set(candidate['right_hand_selection']['arranged_measures'])
    neighborhoods=[]
    for i in sorted(changed):
        a,z=max(1,i-1),min(len(bars),i+1)
        if neighborhoods and a<=neighborhoods[-1][1]+1:
            neighborhoods[-1][1]=max(neighborhoods[-1][1],z)
        else:
            neighborhoods.append([a,z])
    for first,last in neighborhoods:
        a,z=bars[first-1]['start_tick'],bars[last-1]['end_tick']
        view=dict(guitar)
        for field in ('notes','fingering_diagrams'):
            view[field]=[n for n in guitar[field] if n['start_tick']<z and n['end_tick']>a]
        result=check(view)
        if not result['valid']:
            return result
    return {'valid':True,'scope':'changed_bars_with_both_neighboring_measures',
            'checked_ranges':neighborhoods,
            'preserved_default_issue':{k:old[k] for k in ('tick','reason')}}


def editor_path(program, identity, original, *, prepare=False):
    directory = program / 'HTML/runtime/default_right_hand_sources' / identity
    receipt = directory / '编辑来源.json'
    if not receipt.exists():
        if prepare:
            from current_right_hand_score import catalogue_name
            raw=read(original)
            song=catalogue_name(original,raw['accepted_vocal_project']['title'],program.parent)
            for folder in ('成品乐谱/服务器回传/乐谱','主机回传/乐谱'):
                pdf=song_guitar_pdf(program.parent/folder/song,song)
                if pdf is not None and raw['accepted_vocal_project']['timing']['meter']==[4,4]:
                    prepare_editor(program,directory,original,pdf,song)
                    return editor_path(program,identity,original)
        if directory.exists():
            raise ValueError('当前默认谱的可编辑来源尚未核对完成')
        return original
    recorded = read(receipt)
    target = directory / 'editor/project.json'
    pdf=default_pdf_for_record(program,directory,recorded)
    if file_hash(original)!=recorded['original_sha256'] or file_hash(pdf)!=recorded['default_pdf_sha256']:
        version=directory.parent/(identity[:16]+'-'+file_hash(pdf)[:16]+'-'+file_hash(original)[:16])
        if version!=directory:
            if prepare and not (version/'编辑来源.json').is_file():
                prepare_editor(program,version,original,pdf,recorded['song'])
            if (version/'编辑来源.json').is_file():
                return editor_path(program,version.name,original)
        raise ValueError('正式谱或右手编辑来源已经改变，请重新绑定本次发布的默认谱')
    if file_hash(target) != recorded['editor_sha256']:
        raise ValueError('正式谱或右手编辑来源已经改变，请重新绑定本次发布的默认谱')
    return target


def prepare_editor(program,directory,original,pdf,song):
    """首次打开当前默认谱时核验；比对成功后才安装可供右手编辑的工程。"""
    import shutil
    import subprocess
    import tempfile
    from platform_runtime import MODEL_PYTHON,PRINT_PYTHON
    directory.parent.mkdir(parents=True,exist_ok=True)
    stage=Path(tempfile.mkdtemp(prefix='.default-',dir=directory.parent))
    html=program/'HTML'
    pdf_digest=file_hash(pdf)
    def run(args):
        subprocess.run(args,cwd=html,check=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                       creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    try:
        run([MODEL_PYTHON,'-B',html/'scripts/prepare_print_source.py','--source',original.parent,
             '--output',stage/'prepared','--layout-only'])
        args=[PRINT_PYTHON,'-B','-m','printing.engine','--source',stage/'prepared','--output',stage/'printed','--layout-only']
        breaks=original.parent/'guitar/printed_system_breaks.json'
        if breaks.is_file():args+=['--system-breaks',breaks]
        run(args)
        copies=list((stage/'printed').glob('*.pdf'))
        if len(copies)!=1:raise ValueError('默认谱重印没有得到唯一一份 PDF')
        report=read(stage/'printed/verification.json')
        if not report.get('passed'):raise ValueError('默认谱重印未通过排版检查')
        compare="""import hashlib,sys,pypdfium2 as pdfium
def pages(path):
    with pdfium.PdfDocument(path) as doc:
        result=[]
        for i in range(len(doc)):
            page=doc[i];bitmap=page.render(scale=120/72)
            result.append((bitmap.width,bitmap.height,hashlib.sha256(bytes(bitmap.buffer)).digest()))
            bitmap.close();page.close()
        return result
if pages(sys.argv[1])!=pages(sys.argv[2]):sys.exit(1)
"""
        identity=dict(song=song,source=file_hash(original),pdf=pdf_digest,pages=report['pages'])
        (stage/'身份.json').write_text(json.dumps(identity,ensure_ascii=False),encoding='utf8')
        basis=extract(stage,pdf)
        try:
            run([PRINT_PYTHON,'-B','-c',compare,str(pdf),str(copies[0])])
        except subprocess.CalledProcessError:
            # 两台机器的中文字体可能不同。接受已在出版机器逐页核过的同一份演奏数据。
            proofs=program/'HTML/runtime/published_default_fingerprints.json'
            proof=read(proofs).get(directory.name,{}) if proofs.is_file() else {}
            if proof!={'source':identity['source'],'pdf':pdf_digest,'music':music_hash(basis)}:
                raise ValueError('当前重印结果与正式默认谱未对上，已停止套用右手弹法')
        editable=editor_project(stage,basis)
        dest=stage/'editor/guitar'
        dest.mkdir(parents=True)
        target=dest.parent/'project.json'
        target.write_text(json.dumps(editable,ensure_ascii=False),encoding='utf8')
        (stage/'演奏基准.json').write_text(json.dumps(basis,ensure_ascii=False),encoding='utf8')
        page,=[p for p in (stage/'printed').glob('*.html') if p.name!='index.html']
        shutil.copyfile(page,dest/'score.html')
        (dest/'score_full.html').write_text(full_editor_page(editable),encoding='utf8')
        shutil.copyfile(stage/'prepared/guitar/repeat_plan.json',dest/'repeat_plan.json')
        if file_hash(pdf)!=pdf_digest or file_hash(original)!=identity['source']:
            raise ValueError('读取期间正式谱发生变化，请重新打开')
        shutil.copyfile(pdf,stage/'已发布默认谱.pdf')
        record=dict(song=song,original_sha256=identity['source'],default_pdf_sha256=pdf_digest,editor_sha256=file_hash(target))
        (stage/'编辑来源.json').write_text(json.dumps(record,ensure_ascii=False),encoding='utf8')
        try:
            stage.rename(directory)
        except OSError:
            if not (directory/'编辑来源.json').is_file():raise
    except subprocess.CalledProcessError as error:
        raise ValueError('准备当前默认谱失败。'+(error.stderr or b'').decode('utf8',errors='replace')[-500:]) from error
    finally:
        if stage.exists() and stage.parent==directory.parent and stage.name.startswith('.default-'):
            shutil.rmtree(stage)


def music_hash(baseline):
    material=[baseline['measures'],baseline['route_sha256'],baseline['prepared_sha256']]
    return hashlib.sha256(json.dumps(material,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def verify_editor_source(program, path, project):
    path = path.resolve()
    registry = program / 'HTML/runtime/default_right_hand_sources'
    if path.parent.name != 'editor' or path.parents[2] != registry.resolve():
        raise ValueError('右手基准必须来自已核验的当前默认谱')
    record = read(path.parents[1] / '编辑来源.json')
    if (file_hash(path) != record['editor_sha256'] or project['printed_default_source']['pdf'] != record['default_pdf_sha256']
            or file_hash(default_pdf_for_record(program,path.parents[1],record)) != record['default_pdf_sha256']):
        raise ValueError('右手基准与当前正式 PDF 不匹配')
    return {'valid':True, 'status':'verified_printed_default', 'pdf_sha256':record['default_pdf_sha256']}


def save_print_input(project, directory, output):
    """沿同一默认谱的路线绘制候选；共用行的每一遍须能读出选定的动作。"""
    from collections import defaultdict
    from shutil import copyfile
    from guitar_pattern_performance import performance_notes
    from guitar_song_form import source_digest
    import sys
    program = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(program/'HTML/scripts'))
    from prepare_print_source import draw_saved_route
    prepared = directory/'prepared'
    plan = read(prepared/'guitar/repeat_plan.json')
    bars = plan['actual_measure_timeline']
    meta = project['printed_default_source']
    if file_hash(prepared/'guitar/repeat_plan.json') != meta['route'] or file_hash(prepared/'project.json') != meta['prepared']:
        raise ValueError('当前默认谱的路线或演奏来源已改变')
    guitar = project['arrangements']['guitar']
    from guitar_performance_actions import performance_measure_signature, validate_effective_bindings
    validate_effective_bindings(guitar)
    performance_notes(guitar)
    actions, techniques = performance_layers(guitar)
    signatures = {}
    def signature(number):
        if number not in signatures:
            signatures[number] = performance_measure_signature(project, bars[number-1], guitar)
        return signatures[number]
    if len(meta['printed']) != len(bars) or any(not 1 <= n <= len(bars) for n in meta['printed']):
        raise ValueError('共用小节对照表与实际演奏路线不符')
    for i, source in enumerate(meta['printed'], 1):
        if source != i and signature(i) != signature(source):
            raise ValueError(f'实际第 {i} 格与共用的第 {source} 格演奏不同，禁止只印第一遍')
    target = output/'guitar'
    target.mkdir(parents=True,exist_ok=True)
    copyfile(prepared/'guitar/repeat_plan.json',target/'repeat_plan.json')
    if plan.get('blocks'):
        draw_saved_route(project,plan,output)
    else:
        printed_project = read(prepared/'project.json')
        form = printed_project['guitar_performance_edition']
        from bisect import bisect_right
        starts = [bar['start_tick'] for bar in bars]
        indexed = defaultdict(list)
        for n in guitar['notes']:
            indexed[bisect_right(starts, n['start_tick'])].append(n)
        for i, (m, bar) in enumerate(zip(form['measures'], bars, strict=True), 1):
            t, z = bar['start_tick'], bar['end_tick']
            gestures, relations = display_layers(actions, techniques, t, z)
            if gestures or 'actions' in m:
                m['actions'] = gestures
            if relations or 'techniques' in m:
                m['techniques'] = relations
            if gestures or relations or i in project.get('right_hand_selection', {}).get('arranged_measures', ()):
                m['notes'] = [dict(at=n['start_tick']-t, length=n['end_tick']-n['start_tick'],
                                   string=n['string'], fret=n['fret'], pitch=n['pitch_midi'], velocity=n['velocity'])
                              for n in indexed[i]]
        form['source'] = source_digest(project)
        project = {**project,'guitar_performance_edition':form}
        voice = prepared/'performance_voice.json'
        if voice.is_file():
            copyfile(voice, output/'performance_voice.json')
        else:
            # 较早的本机清理只保留经过绑定的演奏工程和路线。用同一工程恢复原人声谱层。
            sys.path.insert(0, str(program/'HTML'))
            from printing.performance_voice import original_layers
            (output/'performance_voice.json').write_text(
                json.dumps(original_layers(printed_project, bars), ensure_ascii=False), encoding='utf8')
    (output/'project.json').write_text(json.dumps(project,ensure_ascii=False),encoding='utf8')
    (target/'score.html').write_text('<meta charset="utf-8"><title>吉他右手审阅</title>',encoding='utf8')
    proof = {'project':file_hash(output/'project.json'),'route':meta['route'],'default_pdf':meta['pdf']}
    (output/'printed_default_packet.json').write_text(json.dumps(proof),encoding='utf8')


def grip(name, frets, location):
    strings = {str(s): int(f) for s, f in frets.items() if int(f) >= 0}
    require_printed(name, [(s, strings.get(str(s), -1)) for s in range(6, 0, -1)], location)
    return {'name': name, 'frets': strings}


def _save_rests(measures):
    """按实际演奏遍次计算没有任何弦发声的区间，包括整小节休止和跨线余音。"""
    until = 0
    for m in measures:
        start, end = m['start'], m['end']
        rests = []
        until = max(start, until)
        for n in sorted(m['notes'], key=lambda n: n['at']):
            tick = start + n['at']
            if tick > until:
                rests.append(dict(at=until-start, length=tick-until))
            until = max(until, tick+n['length'])
        if until < end:
            rests.append(dict(at=until-start, length=end-until))
        m['rests'] = rests


def _rebuild_bindings(guitar, measures, notes):
    """以纸面来源小节的相对拍位为模板，按每遍真实弦品重新找音。"""
    from collections import defaultdict
    from accompaniment_policy import uses_v311_plan, uses_v312_plan
    from default_guitar_song_plan_v27 import SOURCE, is_source_note, refresh_picking_ranges
    from guitar_performance_actions import validate_effective_bindings
    actions, techniques = performance_layers(guitar)
    protocol8 = uses_v311_plan(guitar.get('default_right_hand_policy_version'))
    portable = uses_v312_plan(guitar.get('default_right_hand_policy_version'))
    recorded_kinds = ('source_picking',)
    extra_fields = ()
    if portable:
        from default_guitar_song_plan_v28 import PIANO_ORIGIN, refresh_picking_ranges

        recorded_kinds += (PIANO_ORIGIN,)
        extra_fields = ('arrangement_origin', 'arrangement_role', 'source_pitch_midi', 'source_octave_shift',
                        'source_accent', 'piano_to_guitar_ref', 'requires_source_legato', 'source_onset_us')
    by_visit = {e['start_tick']:e for e in actions if e.get('realization_kind')=='transcribed_strum'}
    picking_actions = {(e['start_tick'], tuple(e['strings'])): e for e in actions
                       if e.get('realization_kind') in recorded_kinds}
    technique_sources = {(t['start_tick'], t['target_tick'], t['string'], t['kind']): t for t in techniques}
    old_notes = {n['id']: n for n in guitar['notes']}
    actual_notes = {(n['start_tick'], n['string'], n['fret']): n for n in old_notes.values()}
    old_attacks = defaultdict(list)
    for e in guitar.get('attack_events', ()):
        old_attacks[e['start_tick']].append(e)
    onsets = defaultdict(dict)
    for n in notes:
        group = onsets[n['start_tick']]
        if n['string'] in group:
            raise ValueError(f'同拍同弦重复起音 {n["id"]}')
        group[n['string']] = n
        if protocol8:
            original = actual_notes.get((n['start_tick'], n['string'], n['fret']))
            if is_source_note(n) and original is None:
                raise ValueError(f'实印拨弦缺少该遍弦品与拍位的演奏证据 {n["id"]}')
            for k in ('picking_measure', 'picking_grid', 'picking_stop_tick', 'source_picking_ref', 'source_recovery_ref',
                      'source_legato_ref', 'verified_lead', 'right_hand_duration_ticks', 'right_hand_duration_source',
                      *extra_fields):
                n.pop(k, None)
                if original is not None and k in original:
                    n[k] = original[k]
    default, links, attacks = [], [], []
    legato_targets = set()
    for visit, m in enumerate(measures, 1):
        start, end = m['start'], m['end']
        origin = measures[m['printed_measure']-1]['start']
        events = m.get('actions')
        if events is None:
            events = relative_rows(actions, origin, origin+end-start)
        gestured = defaultdict(set)
        for index, event in enumerate(events):
            e = dict(event)
            tick = start + e.pop('at')
            if tick in by_visit:
                e = dict(by_visit[tick])
            elif origin!=start and e.get('realization_kind')=='transcribed_strum':
                raise ValueError(f'第 {visit} 小节缺少该遍逐声扫弦证据')
            strings = e.get('strings', [])
            recorded = protocol8 and e.get('realization_kind') in recorded_kinds
            if recorded:
                actual = picking_actions.get((tick, tuple(strings)))
                if actual is None:
                    raise ValueError(f'第 {visit} 小节缺少该遍实奏拨弦证据 {tick}')
                e = dict(actual)
            group = onsets[tick]
            if any(s not in group for s in strings):
                raise ValueError(f'第 {visit} 小节动作找不到对应弦音 {tick}')
            ids = [group[s]['id'] for s in strings]
            chord = group[strings[0]].get('chord_id') if strings else next(
                (h['id'] for h in guitar['readable_harmony'] if h['start_tick'] <= tick < h['end_tick']), None)
            identity = e['id'] if recorded else f'default_action_{visit}_{index}'
            e.update(id=identity, start_tick=tick, measure=visit,
                     note_ids=ids, chord_id=chord)
            for s in strings:
                if 'default_action_id' in group[s]:
                    group[s]['default_action_id'] = e['id']
                if recorded:
                    group[s].update(default_action_id=e['id'], picking_measure=visit,
                                    right_hand_duration_ticks=e['action_span_ticks'])
            default.append(e)
            if ids:
                attack = dict(e)
                if recorded:
                    attack.update(source=SOURCE, stroke=None, right_hand_duration_source=SOURCE,
                                  right_hand_duration_ticks=e['action_span_ticks'])
                attacks.append(attack)
                gestured[tick].update(strings)
        relations = m.get('techniques')
        if relations is None:
            relations = relative_rows(techniques, origin, origin+end-start)
        for index, relation in enumerate(relations):
            t = dict(relation)
            tick = start + t.pop('at')
            target = start + t.pop('target_at')
            s = t['string']
            a, b = onsets[tick].get(s), onsets[target].get(s)
            if (not a or not b or a['fret'] != t['from_fret'] or b['fret'] != t['to_fret']
                    or a['end_tick'] != target):
                raise ValueError(f'第 {visit} 小节技巧端点与实际演奏不符 {tick}')
            identity = f'default_technique_{visit}_{index}'
            if protocol8 and (is_source_note(a) or is_source_note(b)):
                actual = technique_sources.get((tick, target, s, t['kind']))
                if not actual or not actual.get('source_legato_ref'):
                    raise ValueError(f'第 {visit} 小节缺少该遍的技巧来源 {tick}')
                t['source_legato_ref'] = actual['source_legato_ref']
                identity = actual['id']
            t.update(id=identity, measure=visit, start_tick=tick, target_tick=target,
                     from_note_id=a['id'], to_note_id=b['id'], from_finger=a['finger'], to_finger=b['finger'])
            links.append(t)
            if not t.get('right_hand_reattack'):
                legato_targets.add(b['id'])
                if b.get('articulation_origin') == 'left_hand_legato':
                    b['articulation_ref'] = t['id']
        for at in sorted({n['at'] for n in m['notes']}):
            tick = start + at
            remaining = {s: n for s, n in onsets[tick].items()
                         if s not in gestured[tick] and n['id'] not in legato_targets}
            # A legacy attack may have several simultaneous groups. Match the printed
            # source strings first, then account for revoiced strings of this visit.
            for index, template in enumerate(old_attacks[origin+at]):
                picked = [old_notes[i]['string'] for i in template.get('note_ids', ()) if i in old_notes]
                group = [remaining.pop(s) for s in picked if s in remaining]
                if not group:
                    continue
                event = dict(template, start_tick=tick, note_ids=[n['id'] for n in group],
                             chord_id=group[0].get('chord_id'))
                if 'id' in event:
                    event['id'] = f'default_attack_{visit}_{at}_{index}'
                if 'strings' in event:
                    event['strings'] = [n['string'] for n in group]
                if 'measure' in event:
                    event['measure'] = visit
                attacks.append(event)
            if remaining:
                group = list(remaining.values())
                attacks.append(dict(start_tick=tick, kind='pinch' if len(group)>1 else 'pluck',
                                    note_ids=[n['id'] for n in group], chord_id=group[0].get('chord_id')))
    guitar['notes'] = notes
    guitar['attack_events'] = sorted(attacks, key=lambda e: e['start_tick'])
    if default or 'default_pattern_actions' in guitar:
        guitar['default_pattern_actions'] = default
    if links or 'instrumental_techniques' in guitar:
        guitar['instrumental_techniques'] = links
    if protocol8:
        refresh_picking_ranges(guitar)
    validate_effective_bindings(guitar)


def read_stationary_score(directory, project, plan):
    """谱面上的每个实际唱段按 occurrence 展开，有分支六线谱的地方单读。"""
    from collections import Counter, defaultdict
    from guitar_repeat_variants import block_variants

    evidence = directory / 'printed/evidence'
    from guitar_strum_notation import read_visible_strums
    guitar = project['arrangements']['guitar']
    actions, techniques = performance_layers(guitar)
    guide = read(evidence / '左手参考图.json')
    library = guide['grips']
    shapes = {k: grip(g['name'], g['frets'], k) for k, g in library.items()}
    by_id = {n['id']: n for n in project['arrangements']['guitar']['notes']}
    bars = plan['actual_measure_timeline']
    visits = {}
    alternatives = defaultdict(Counter)
    for block in plan['blocks']:
        for offset in range(block['length_bars']):
            visits[block['canonical_first'] + offset] = [o['first'] + offset for o in block['occurrences']]
        for variant in block_variants(plan, block):
            alternatives[variant['canonical_measure']][(variant['source_measure'], variant['pass'])] += 1
    result = {}
    for path in sorted(evidence.glob('row_*.svg')):
        for unit in ET.parse(path).getroot().iter():
            if 'data-print-measure' not in unit.attrib:
                continue
            number = int(unit.get('data-print-measure'))
            visible = [e for e in unit if e.get('data-variant-source-measure')]
            addresses = Counter((int(e.attrib['data-variant-source-measure']), int(e.attrib['data-variant-pass']))
                                for e in visible if e.get('data-variant-canonical-measure') == str(number))
            if addresses != alternatives[number] or sum(addresses.values()) != len(visible):
                raise ValueError(f'共用第 {number} 小节的实印变奏或遍次与路线不符')
            branches = {int(e.attrib['data-variant-source-measure']): e for e in visible}
            for visit in visits[number]:
                lane = branches.get(visit, unit)
                printed = visit if visit in branches else number
                origin = bars[printed - 1]['start_tick']
                changes = []
                for e in lane:
                    if e.get('data-inline-chart') == 'true':
                        shape = shapes[e.attrib['data-chart-key']]
                        if shape['name'] != e.attrib['data-chord-name']:
                            raise ValueError(f'第 {visit} 小节实印和弦名与图不符')
                        changes.append({'at': int(e.attrib['data-start-tick']) - origin, **shape})
                tab, = [e for e in lane if e.get('data-shared-tab') == 'true']
                notes = []
                ties = []
                for e in tab.iter():
                    if 'data-note-id' not in e.attrib:
                        continue
                    n = by_id[e.attrib['data-note-id']]
                    if e.get('data-continuation') == 'true':
                        ties.append((n['string'],n['fret']))
                        continue
                    if (int(e.attrib['data-string']), int(e.attrib['data-fret']), int(e.attrib['data-start-tick'])) != (
                            n['string'], n['fret'], n['start_tick']):
                        raise ValueError(f'第 {visit} 小节实印弦品或起音与工程不符')
                    notes.append({'at': n['start_tick'] - origin, 'length': n['end_tick'] - n['start_tick'],
                                  'string': n['string'], 'fret': n['fret'], 'source_id': n['id']})
                end = bars[printed - 1]['end_tick']
                gestures = relative_rows(actions, origin, end)
                wanted = Counter(i for e in gestures if e['kind'] == 'strum' for i in e['note_ids'])
                decoded, errors = read_visible_strums(tab, guitar, guide=guide)
                if errors or wanted != Counter(r[0] for r in decoded):
                    raise ValueError(f'第 {visit} 小节扫弦箭头与实际弦音不符 {errors}')
                for identity, string, fret, tick in decoded:
                    notes.append(dict(at=tick-origin, length=by_id[identity]['end_tick']-tick,
                                      string=string, fret=fret, source_id=identity))
                if decoded:
                    notes.sort(key=lambda n: n['at'])
                if visit in result:
                    raise ValueError(f'第 {visit} 小节实际路线重复占位')
                result[visit] = {'printed_measure': printed, 'changes': changes, 'notes': notes, 'incoming_ties':ties,
                                 'actions': gestures, 'techniques': relative_rows(techniques, origin, end)}
    if set(result) != set(range(1, len(bars) + 1)):
        raise ValueError('已印路线未覆盖全曲')
    for i in range(1,len(bars)):
        before, after = result[i], result[i+1]
        if after['printed_measure'] == before['printed_measure']+1:
            continue
        boundary=bars[i]['start_tick']
        for j in range(i,0,-1):
            m = result[j]
            for n in m['notes']:
                start=bars[j-1]['start_tick']+n['at']
                if start+n['length']>boundary and (n['string'],n['fret']) not in after['incoming_ties']:
                    n['length_on_linear_source']=n['length']
                    n['length']=boundary-start
    return [result[i] for i in range(1, len(bars) + 1)]


def read_performance_score(directory, project, bars):
    form = project['guitar_performance_edition']
    from guitar_performing_score import verify_strings
    guitar = project['arrangements']['guitar']
    verify_strings(form, bars, guitar)
    actions, techniques = performance_layers(guitar)
    rows = []
    if len(form['measures']) != len(bars):
        raise ValueError('演奏表小节数不同')
    for i, m in enumerate(form['measures'], 1):
        changes = [dict(at=h['at'], **grip(h['grip']['name'], h['grip']['frets'], str(i))) for h in m['grips']]
        notes = [{k: n[k] for k in ('at', 'length', 'string', 'fret', 'velocity') if k in n} for n in m['notes']]
        start, end = bars[i-1]['start_tick'], bars[i-1]['end_tick']
        gestures = relative_rows(actions, start, end)
        if 'actions' in m:
            metadata = {(e['at'], e['kind']): e for e in gestures}
            gestures = [{**metadata.get((e['at'], e['kind']), {}), **e} for e in m['actions']]
        links = relative_rows(techniques, start, end)
        if 'techniques' in m:
            metadata = {(t['at'], t['string']): t for t in links}
            links = [{**metadata.get((t['at'], t['string']), {}), **t} for t in m['techniques']]
        rows.append(dict(printed_measure=i, changes=changes, notes=notes, editable=m['editable'],
                         actions=gestures, techniques=links))
    from html.parser import HTMLParser
    class Visits(HTMLParser):
        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            if 'data-plays' not in a:
                return
            n = int(a.get('data-bar') or a['data-alt-bar'])
            for visit in map(int,a['data-plays'].split(',')):
                if visit in seen:
                    raise ValueError(f'演奏表第 {visit} 格出现两次')
                seen.add(visit)
                rows[visit-1]['printed_measure'] = n
    seen = set()
    Visits().feed((directory/'printed/吉他弹唱反复谱.html').read_text(encoding='utf8'))
    if seen != set(range(1,len(bars)+1)):
        raise ValueError('成品反复谱没有覆盖所有遍次')
    return rows


def extract(directory, current_pdf):
    """先核当前正式 PDF 身份，再读已经逐页比对过的打印中间文件。"""
    identity = read(directory / '身份.json')
    if file_hash(current_pdf) != identity['pdf']:
        raise ValueError('默认谱已经更新，请先按当前正式 PDF 重新核对打印来源')
    prepared = directory / 'prepared'
    project = read(prepared / 'project.json')
    plan = read(prepared / 'guitar/repeat_plan.json')
    bars = plan['actual_measure_timeline']
    measures = (read_stationary_score(directory, project, plan) if plan.get('blocks')
                else read_performance_score(directory, project, bars))
    current = None
    guitar = project['arrangements']['guitar']
    authoritative = project.get('harmony_v2', {}).get('measures')
    if authoritative is not None and len(authoritative) != len(bars):
        raise ValueError('实印路线与已确认和弦表的小节数不同')
    for index, (b, m) in enumerate(zip(bars, measures)):
        duration = b['end_tick'] - b['start_tick']
        if any(not 0 <= e['at'] < duration for e in m['notes'] + m['changes']):
            raise ValueError(f"第 {b['number']} 小节有跨界起音")
        m.update(start=b['start_tick'], end=b['end_tick'], capo=capo_at(guitar, b['start_tick']))
        changes = sorted(m['changes'], key=lambda h: h['at'])
        if authoritative is not None:
            bar = authoritative[index]
            if (bar['start_tick'], bar['end_tick']) != (m['start'], m['end']):
                raise ValueError(f"第 {index+1} 小节实印路线与和弦表的起止时刻不同")
            events = bar['events']
            # A chart may be printed at the first pluck of an instrumental span.
            # Verify the visible instructions before restoring exact span boundaries for editing.
            for change in changes:
                event = next((e for e in events if e['at'] <= change['at'] < e['end_at']), None)
                if not event or (change['name'], change['frets']) != (event['shape_name'], event['frets']):
                    raise ValueError(f"第 {index+1} 小节的实印和弦图与已确认指法不一致")
            if not events:
                current = None
            visible = current
            cursor = 0
            for n in sorted(m['notes'], key=lambda note: note['at']):
                while cursor < len(changes) and changes[cursor]['at'] <= n['at']:
                    visible = changes[cursor]
                    cursor += 1
                event = next((e for e in events if e['at'] <= n['at'] < e['end_at']), None)
                if event and (not visible or (visible['name'], visible['frets']) != (event['shape_name'], event['frets'])):
                    raise ValueError(f"第 {index+1} 小节起音 {n['at']} 的实印指法与和弦表不一致")
            if changes:
                current = changes[-1]
            m['grips'] = [dict(at=e['at'], name=e['shape_name'], frets=e['frets']) for e in events]
            continue
        if current is not None and (not changes or changes[0]['at']):
            changes.insert(0, dict(at=0, **current))
        if changes:
            current = {k: changes[-1][k] for k in ('name', 'frets')}
        m['grips'] = changes
    _save_rests(measures)
    return {'default_pdf_sha256': identity['pdf'], 'pages': identity['pages'], 'song': identity['song'],
            'prepared_sha256': file_hash(prepared / 'project.json'),
            'route_sha256': file_hash(prepared / 'guitar/repeat_plan.json'), 'measures': measures}


def legacy_editor_attacks(guitar, bars, printed):
    """旧编辑工程只保存展开后的音符。按其已核对路线在内存恢复起音表。"""
    from collections import defaultdict
    from bisect import bisect_right
    starts = [b['start_tick'] for b in bars]
    indexed = defaultdict(list)
    for n in guitar['notes']:
        i = bisect_right(starts, n['start_tick'])-1
        indexed[i].append(dict(at=n['start_tick']-starts[i]))
    measures = [dict(start=b['start_tick'], end=b['end_tick'], printed_measure=printed[i],
                     notes=indexed[i], actions=[], techniques=[]) for i, b in enumerate(bars)]
    view = dict(guitar)
    _rebuild_bindings(view, measures, guitar['notes'])
    return view['attack_events']


def editor_project(directory, baseline, *, prepared_project=None):
    """把谱面展开到演奏时间；每个新起音追溯到纸上同一根弦同一品。"""
    from bisect import bisect_right
    from accompaniment_analysis import CHORD_TYPES, SongClock, chord_name
    from accompaniment_arrange import TUNING, grip_info
    from accompaniment_policy import uses_v311_plan
    from approved_guitar_grips import approved_fingering, chord_key
    from guitar_pattern_selection import describe_source
    from copy import deepcopy
    project = read(directory / 'prepared/project.json') if prepared_project is None else deepcopy(prepared_project)
    guitar = project['arrangements']['guitar']
    protocol8 = uses_v311_plan(guitar.get('default_right_hand_policy_version'))
    measures = baseline['measures']
    eligible = set(describe_source(project)['eligible_measures'])
    originals = {n['id']: n for n in guitar['notes']}
    by_onset = {(n['start_tick'], n['string'], n['fret']): n for n in originals.values()}
    clock = SongClock(project['accepted_vocal_project'])
    original_harmony = guitar['readable_harmony']
    chord_starts = [h['start_tick'] for h in original_harmony]
    harmony, diagrams, notes = [], [], []
    editable = []
    for i, m in enumerate(measures, 1):
        origin = measures[m['printed_measure'] - 1]['start']
        printed_measure = measures[m['printed_measure']-1]
        same_meter_span = (m['end']-m['start']==printed_measure['end']-printed_measure['start']==1920)
        if m['printed_measure'] in eligible and m.get('editable', True) and same_meter_span and m['capo']==printed_measure['capo']:
            editable.append(i)
        if project.get('harmony_v2') and not m['grips']:
            harmony.extend(h for h in original_harmony if h['name'] == 'N.C.'
                           and m['start'] <= h['start_tick'] < m['end'])
        for j, h in enumerate(m['grips']):
            start = m['start'] + h['at']
            end = m['start'] + m['grips'][j + 1]['at'] if j + 1 < len(m['grips']) else m['end']
            key = original_harmony[max(0, bisect_right(chord_starts, start) - 1)]['key']
            capo = capo_at(guitar, start)
            root, quality, bass = chord_key(h['name'])
            root, bass = (root + capo) % 12, (bass + capo) % 12
            ident = f'default_chord_{i}_{j}'
            name = chord_name(root, quality, bass, key)
            chord = dict(id=ident, root_pc=root, quality=quality, bass_pc=bass, name=name, key=key,
                         pitch_classes=[(root + step) % 12 for step in CHORD_TYPES[quality]],
                         start_tick=start, end_tick=end, start_seconds=clock.seconds(start),
                         end_seconds=clock.seconds(end), identity=[root,quality,bass],
                         default_shape=h['name'], default_frets=h['frets'])
            harmony.append(chord)
            frets = {int(s): f for s, f in h['frets'].items()}
            row = require_printed(h['name'], [(s, frets.get(s, -1)) for s in range(6, 0, -1)], i)
            info = approved_fingering(row) if row is not None else grip_info(frets)
            if not info:
                raise ValueError(f"谱面第 {i} 格的 {h['name']} 无法读回左手指法")
            held = all(h['frets'].get(str(n['string']))==n['fret'] for n in m['notes']
                       if start <= m['start']+n['at'] < end)
            if i in editable and held:
                diagrams.append(dict(**info, id='grip_'+ident, chord_id=ident, capo=capo,
                                     start_tick=start, end_tick=end, frets=h['frets'], shape_name=h['name'],
                                     sounding_name=name, simplified=False, reason='published_default_grip'))
        for idx, n in enumerate(m['notes']):
            t = m['start'] + n['at']
            actual = by_onset.get((t, n['string'], n['fret'])) if protocol8 else None
            old = actual or originals.get(n.get('source_id')) or by_onset.get((origin+n['at'], n['string'], n['fret']), {})
            unchanged = old and old['start_tick'] == t and old['end_tick'] == t+n['length']
            chord = next((h for h in reversed(harmony) if h['start_tick'] <= t < h['end_tick']), None)
            note = dict(old)
            note.update(id=old['id'] if unchanged else f'default_note_{i}_{idx}',
                        start_tick=t, end_tick=t+n['length'], fret=n['fret'], string=n['string'],
                        pitch_midi=TUNING[n['string']]+capo_at(guitar,t)+n['fret'],
                        velocity=n.get('velocity', old.get('velocity',76)), role=old.get('role','harmony'),
                        section=old.get('section','vocal' if i in editable else 'instrumental'),
                        finger=old.get('finger',0), hand_position=old.get('hand_position',1),
                        chord_id=chord['id'] if chord else old.get('chord_id'))
            notes.append(note)
    if len({n['id'] for n in notes}) != len(notes):
        raise ValueError('谱面音符编号重复')
    guitar.update(readable_harmony=harmony, fingering_diagrams=diagrams)
    _rebuild_bindings(guitar, measures, notes)
    project.pop('guitar_performance_edition', None)
    project['printed_default_source'] = dict(binding_version=1, pdf=baseline['default_pdf_sha256'], song=baseline['song'],
                                            prepared=baseline['prepared_sha256'], route=baseline['route_sha256'],
                                            eligible=editable, printed=[m['printed_measure'] for m in measures])
    prior_reviews = guitar.pop('applied_picking_reviews', [])
    if prior_reviews:
        project['printed_default_source']['prior_picking_reviews'] = prior_reviews
    guide = directory / 'printed/evidence/左手参考图.json'
    if guide.is_file():
        project['published_default_guide'] = read(guide)
    return project
