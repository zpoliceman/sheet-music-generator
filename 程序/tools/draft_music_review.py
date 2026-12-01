"""待校对草稿的真实来源、音乐摘要和可见标记；不赋予正式音乐认可。"""
from copy import deepcopy
from pathlib import Path
from workspace_location import is_run_path
import hashlib
import json
from score_export import read_json,save_json,sha256

ROOT=Path(__file__).resolve().parents[1]
NOTICE='待校对自动草稿：请结合原唱核对拍速、首拍、歌词和伴奏。'
BANNER='<div class="draft-music-notice" style="padding:12px 18px;background:#fff3d6;color:#744b10;border-bottom:1px solid #e4c987;font:15px/1.7 Microsoft YaHei,sans-serif">'+NOTICE+'</div>'


def fingerprint(project):
    fields=('id','pitch_midi','start_tick','end_tick','string','fret','velocity','role')
    payload={'voice':project['accepted_vocal_project'],'harmony':project['shared_analysis']['harmony'],
             'timing':project['shared_analysis']['timing'],'binding':project['shared_analysis']['input_binding'],
             'notes':{name:[{k:n[k] for k in fields if k in n} for n in arr['notes']]
                      for name,arr in project['arrangements'].items()}}
    return hashlib.sha256(json.dumps(payload,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode('utf-8')).hexdigest()


def stamp_draft(project,issues=None):
    previous=project.get('automatic_draft',{})
    if project['arrangements']['guitar']['configuration'].get('complete_grip_motion_version')==1:
        from guitar_harmony_coverage import assess
        project['guitar_harmony_coverage']=assess(project)
    project['automatic_draft']={'version':1,'status':'needs_review','notice':NOTICE,
        'normal_publication_allowed':False,'musical_accuracy_verified':False,
        'issues':deepcopy(issues if issues is not None else previous.get('issues',[])),
        'music_sha256':fingerprint(project)}
    project['music_acceptance']={**project.get('music_acceptance',{}),'status':'needs_review',
                                 'reason':'user_requested_complete_automatic_draft',
                                 'normal_publication_allowed':False}
    return project


def verify_draft(project,path):
    source=Path(path).resolve();review=project.get('automatic_draft',{})
    if (not is_run_path(source, ROOT) or
        (source.parent/'publication.json').exists() or review.get('version')!=1 or
        review.get('status')!='needs_review' or review.get('normal_publication_allowed') is not False or
        review.get('musical_accuracy_verified') is not False or review.get('music_sha256')!=fingerprint(project)):
        raise ValueError('待校对草稿的来源、隔离目录或实际音乐内容不符。')
    binding=project['shared_analysis']['input_binding']
    if project['arrangements']['guitar']['configuration'].get('complete_grip_motion_version')==1:
        from guitar_harmony_coverage import assess
        if project.get('guitar_harmony_coverage')!=assess(project):raise ValueError('草稿实际性质音覆盖记录不能从真实音符重建')
    if sha256(binding['vocal_project'])!=binding['vocal_project_sha256']:
        raise ValueError('草稿的人声来源已改变。')
    for name,row in binding['sources'].items():
        if sha256(row['path'])!=row['sha256']:raise ValueError('草稿原曲音轨已改变：'+name)
    return {'valid':True,'status':'verified_draft_identity_only','musical_accuracy_verified':False,
            'normal_publication_allowed':False,'scope':'source_hashes_and_unchanged_draft_music_not_clock_approval'}


def rhythm_review_notice(project):
    voice = project.get('accepted_vocal_project', {})
    review = voice.get('timing', {}).get('source_rhythm_review', {})
    if review.get('status') != 'needs_review':
        return ''
    timeline = voice.get('timing', {}).get('measure_timeline', [])
    intervals = []
    for issue in review.get('issues', []):
        a, b = issue.get('start_seconds'), issue.get('end_seconds')
        if not isinstance(a, (int, float)) or not isinstance(b, (int, float)):
            continue
        bars = [m['number'] for m in timeline if m['start_seconds'] <= b and m['end_seconds'] > a]
        if bars:
            label = str(min(bars)) if min(bars) == max(bars) else str(min(bars)) + '至' + str(max(bars))
            if label not in intervals:
                intervals.append(label)
    where = ('第' + '、'.join(intervals) + '小节') if intervals else '拍单位、首拍或首尾覆盖'
    return '节拍待校对：' + where + '的原声节拍尚未确定；已保留连续拍点，请结合原唱核对。'


def annotate_delivery(output):
    output=Path(output)
    project_path = output / 'project.json'
    project=read_json(project_path) if project_path.is_file() else None
    note=rhythm_review_notice(project) if project else ''
    if project and project.get('guitar_harmony_coverage'):
        from guitar_harmony_coverage import notice, source_candidates
        from accompaniment_analysis import chord_name
        harmony_note=notice(project)
        note='；'.join(n for n in (note,harmony_note) if n)
        coverage=project['guitar_harmony_coverage'];save_json(output/'guitar_harmony_coverage.json',coverage)
        from beat_phase_alignment import display_measure
        rows=['唱歌时，吉他实际弹了哪些音',
              f"程序检查了唱段里的 {coverage['checked_windows']} 段和弦，其中 {coverage['missing_windows']} 段没有拨齐和弦需要的音。这是程序检查记录，需要你判断的片段另列在听审页。",
              '下面按歌曲时间排列。和弦图画的是左手可以按哪些弦，六线谱写的是右手在这一段实际拨哪些弦。']
        names=['C','C#','D','Eb','E','F','F#','G','Ab','A','Bb','B']
        heard = source_candidates(project)
        rows.extend(['', '下列片段在录音分析中有多种可能的和弦名称。'])
        for row in coverage['windows']:
            if row.get('heard_choice'):
                continue
            evidence = heard.get(row['chord_id'], {})
            alternatives = evidence.get('alternatives', [])
            if not alternatives:
                continue
            options = [chord_name(root, quality, root, {}) for root, quality in alternatives]
            when = row['start_seconds']
            rows.append(f"{int(when//60)}分{when%60:.1f}秒，谱上写 {row['name']}。录音的局部分析还支持 {'、'.join(options)}。")
        rows.extend(['', '下列片段照六线谱弹会少哪些音。分解伴奏有时会有意省音。'])
        for row in coverage['windows']:
            if row['passed']:continue
            seconds=row['start_seconds'];where='、'.join(display_measure(project['accepted_vocal_project'],n) for n in row['measures'])
            picked = '、'.join(names[i] for i in row['actual_pitch_classes']) or '无'
            missing = '、'.join(names[i] for i in row['missing_pitch_classes'])
            rows.append(f"第{where}小节，{int(seconds//60)}分{seconds%60:.1f}秒，和弦 {row['name']}。吉他已经弹出 {picked}，还缺 {missing}。")
            if row.get('accepted_omissions'):
                kept = '、'.join(names[i] for i in row['accepted_omissions'])
                rows.append('    你已听过，这里保留不加 '+kept+' 的弹法。')
            common = set(heard.get(row['chord_id'], {}).get('common_pitch_classes', []))
            disputed = [names[i] for i in row['missing_pitch_classes'] if i not in common and i not in row.get('accepted_omissions',[])]
            if disputed:
                rows.append('    '+ '、'.join(disputed)+' 是否应当弹出，还需要先听原伴奏。')
            slots = len(row['actual_note_ids'])
            needed = len(row['required_pitch_classes'])
            if slots < needed:
                rows.append(f"    现有谱在这里共写了 {slots} 个吉他音，要弹齐列出的音至少需要 {needed} 个。")
        from guitar_local_filling import arrangement_report
        capo_rows = arrangement_report(project['arrangements']['guitar'],project['accepted_vocal_project'])
        if capo_rows:
            rows = ['变调夹与器乐弹法',*capo_rows,'',*rows]
            if project['arrangements']['guitar']['initial_joint_feasibility']['review_capos']:
                note = capo_rows[0]+' '+note
        (output/'和弦实际发声待校对.txt').write_text('\n'.join(rows)+'\n',encoding='utf-8')
    import html
    banner = (BANNER[:-6] + '<br>' + html.escape(note) + '</div>') if note else BANNER
    for name in ('index.html','guitar/score.html','guitar/score_full.html','vocal/score.html'):
        path=output/name
        if not path.is_file():continue
        text=path.read_text(encoding='utf-8')
        text=text.replace('人声简谱沿用已认可成果。','简谱和伴奏来自本次自动分析，尚待校对。')
        text=text.replace('沿用已认可拍轴、小节和人声；本轮整理演唱伴奏右手。','本次自动分析的拍轴、小节和人声仍待校对；本轮整理演唱伴奏右手。')
        if note:
            text=text.replace('已验证拍轴；','沿用本次原声拍点，未决位置待校对；')
        if 'class="draft-music-notice"' not in text:
            import re
            text=re.sub(r'(<body[^>]*>)',lambda m:m.group(1)+banner,text,count=1,flags=re.I)
            path.write_text(text,encoding='utf-8')

    manifest=output/'manifest.json'
    if manifest.is_file():
        data=read_json(manifest)
        for row in data.get('files',[]):
            path=(output/row['path']).resolve()
            if path.is_relative_to(output.resolve()) and path.is_file():
                row.update(sha256=sha256(path),bytes=path.stat().st_size)
        save_json(manifest,data)
