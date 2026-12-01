"""在当前夹位内试改少量自动和声音。老谱继续按原配方重建。"""
from copy import deepcopy

from guitar_articulation_plan import POLICY as ARTICULATION
from guitar_complete_grip_motion import locked_note_ids
from guitar_generated_companion_voicing import eligible
from score_export import PPQ


MAX_EDITS = 5


class CapoChoiceNeeded(ValueError):
    def __init__(self, message, attempts):
        super().__init__(message)
        self.attempts = attempts


def candidates(shared, guitar, tick):
    section = next((s for s in shared['sections'] if s['start_tick'] <= tick < s['end_tick']), None)
    if not section or section['kind'] not in ('intro', 'interlude', 'outro'):
        return []
    start = max(section['start_tick'], tick - shared['statistics']['bar_ticks'])
    nearby = [n for n in guitar['notes'] if n['start_tick'] <= tick and n['end_tick'] > start]
    melody = [n for n in nearby if n.get('source_melody_id')]
    bass = [n for n in nearby if n['role'] == 'bass']
    locked = locked_note_ids(guitar)
    chords = {c['id']: c for c in shared['harmony']}
    choices = []
    for note in nearby:
        onset, end = note['start_tick'], note['end_tick']
        if (not eligible(note) or note['id'] in locked or not note.get('generated_companion_chord_pitch_classes')
                or onset < section['start_tick'] or end > section['end_tick']):
            continue
        # 让已拨响的背景音在旋律下一次起音时放开，保留原先的起音。
        releases = {m['start_tick'] for m in melody if start <= m['start_tick'] <= tick
                    and onset + ARTICULATION['minimum_attack_ticks'] <= m['start_tick'] < end}
        base = dict(note_id=note['id'], failure_tick=tick)
        for release in releases:
            choices.append((0, end-release, -onset, note['id'], dict(base, action='release', end_tick=release)))
        chord = chords.get(note.get('chord_id'))
        if onset < start or end-onset > PPQ or not chord or not any(b['start_tick']==onset for b in bass):
            continue
        held_melody = [m for m in melody if m['start_tick'] <= onset < m['end_tick']]
        if not held_melody:
            continue
        pitch = note['pitch_midi'] % 12
        doubled = any(n['start_tick'] <= onset and n['end_tick'] >= end and n['pitch_midi']%12 == pitch
                      for n in bass + held_melody)
        fifth = (pitch == (chord['root_pc']+7)%12 and pitch in chord['pitch_classes']
                 and len(set(chord['pitch_classes'])) >= 3 and pitch != chord.get('bass_pc'))
        if doubled or fifth:
            choices.append((1, int(not doubled), -onset, note['id'], dict(base, action='omit')))
    return [row[-1] for row in sorted(choices, key=lambda row:row[:-1])]


def apply_edits(shared, guitar, edits):
    if guitar.get('local_filling_edits') or guitar.get('local_filling_omission'):
        raise ValueError('试排需要从原编配重建，不能在已修改的版本上重新计算五音额度。')
    if not edits or len(edits) > MAX_EDITS:
        raise ValueError(f'一首歌最多自动改 {MAX_EDITS} 个伴奏音。')
    notes = {n['id']: n for n in guitar['notes']}
    if len({edit['note_id'] for edit in edits}) != len(edits):
        raise ValueError('同一个自动伴奏音不能在同一次试排里重复修改。')
    for edit in edits:
        if edit not in candidates(shared, guitar, edit['failure_tick']):
            raise ValueError('局部和声音修改与本次夹位、原声或锁定的弹法不符。')
    records = []
    for edit in edits:
        note = notes[edit['note_id']]
        records.append(dict(**edit, original_note=deepcopy(note)))
        if edit['action'] == 'release':
            note['end_tick'] = edit['end_tick']
        else:
            guitar['notes'].remove(note)
    guitar['local_filling_edits'] = records


def difficulty_groups(profiles):
    """横按次数相差至多一次、平均难度相差很小时，先比较两者能否完整保音。"""
    groups = []
    for row in profiles:
        if groups:
            first = groups[-1][0]
            if (abs(row['wide']-first['wide']) <= 1
                    and row['difficulty']-first['difficulty'] <= first['sung_ticks']*.05):
                groups[-1].append(row)
                continue
        groups.append([row])
    return groups


def choose_capo(shared, vocal, capo, reference, context, profiles, arrange):
    from heapq import heappop, heappush
    from itertools import count
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from guitar_initial_feasibility import register_conflict
    groups = difficulty_groups(profiles)
    if capo is not None:
        groups = [[{'capo': capo}]]
    elif not groups:
        # 纯器乐沿用原来的首选算法。若失败，再按相邻夹位试排。
        groups = [[{'capo': None}]]
    preferred = groups[0][0]['capo']
    attempts = []
    capped = set()
    serial = count()
    for group in groups:
        pending, seen = [], set()
        def queue(fret, changes):
            signature = (fret, tuple(sorted((e['note_id'],e['action'],e.get('end_tick',0)) for e in changes)))
            if signature not in seen:
                seen.add(signature)
                heappush(pending,(len(changes),sum(e['action']=='omit' for e in changes),
                                  next(serial),fret,changes))
        for row in group:
            queue(row['capo'], [])
        while pending:
            _, _, _, fret, edits = heappop(pending)
            def try_with(voice_context):
                return arrange(shared,vocal,fret,reference,True,fixed_capo=True,voice_context=voice_context,
                               local_filling=edits or None)
            try:
                if attempts and context.get('folder'):
                    # 每个备选都要写一份可重放的器乐来源。失败的试排只写临时目录。
                    # 能整首弹通后，按完全相同的配方在本次工程保存被选中的来源。
                    Path(context['folder']).mkdir(parents=True,exist_ok=True)
                    with TemporaryDirectory(dir=context['folder'],prefix='capo_trial_',ignore_cleanup_errors=True) as trial:
                        try_with({**context, 'folder':trial})
                result = try_with(context)
            except ValueError as error:
                shape_missing = str(error).startswith('找不到保留性质音的吉他握法')
                if not shape_missing and not register_conflict(error):
                    raise
                actual = getattr(error,'initial_capo',fret)
                if actual is None:
                    raise
                if preferred is None:
                    preferred = actual
                    groups.extend([[{'capo': c}] for c in sorted(range(5),key=lambda c:(abs(c-actual),c)) if c != actual])
                failure = dict(initial_capo=actual, automatic_changes=False, reconciled=False,
                               edits=edits, reason=str(error)[:600])
                tick = getattr(error,'register_failure_tick',None)
                if tick is not None:
                    failure['failed_tick_at_maximum_fret'] = tick
                    failure['active_notes'] = getattr(error,'active_notes',[])
                    failure['conflict_ticks'] = getattr(error,'register_conflict_ticks',[tick])
                if getattr(error,'melody_range_conflict',False):
                    failure['melody_range_conflict'] = True
                attempts.append(failure)
                used = {edit['note_id'] for edit in edits}
                for choice in getattr(error,'local_fillings',()):
                    if choice['note_id'] in used:
                        continue
                    if len(edits) == MAX_EDITS:
                        capped.add(actual)
                        break
                    queue(actual, [*edits,choice])
                continue
            selected = result['configuration']['capo_fret']
            result['initial_joint_feasibility'] = dict(
                version=2, original_initial_capo=selected if preferred is None else preferred,
                selected_initial_capo=selected, fixed_capo_after_source_check=True,
                prototype_reconciliation_requested=False, failed_attempts=attempts,
                maximum_fret=12, all_source_requests_retained=True, musical_accuracy_verified=False,
                maximum_local_edits=MAX_EDITS, applied_edits=edits, profiles=profiles,
                review_capos=sorted(c for c in capped if c != selected))
            return result
    ticks = sorted({a['failed_tick_at_maximum_fret'] for a in attempts if 'failed_tick_at_maximum_fret' in a})
    bars = vocal.get('timing',{}).get('measure_timeline',[])
    measures = sorted({b['number'] for b in bars for t in ticks if b['start_tick'] <= t < b['end_tick']})
    from beat_phase_alignment import display_measure
    location = '、'.join('弱起小节' if label=='弱起' else f'第{label}小节'
                       for label in (display_measure(vocal,n) for n in measures))
    location = location+'，' if location else ''
    tried = '、'.join(str(c) for c in sorted({a['initial_capo'] for a in attempts}))
    raise CapoChoiceNeeded(f'{location}在每首最多改 {MAX_EDITS} 个自动伴奏音的范围内，'
                           f'已试的夹位（{tried} 品）还没有排通，需要选择局部弹法或其他夹位。', attempts)


def choice_summary(guitar):
    decision = guitar.get('initial_joint_feasibility', {})
    if decision.get('version') != 2:
        return ''
    selected = decision['selected_initial_capo']
    edits = len(decision['applied_edits'])
    def position(c):
        return f'夹 {c} 品' if c else '不夹变调夹'
    parts = [f'本谱{position(selected)}，为了保留这个夹位改了 {edits} 个自动伴奏音。']
    preferred = decision['original_initial_capo']
    if preferred != selected:
        parts.append(f'程序最先试了{position(preferred)}的方案。')
    profiles = {row['capo']:row for row in decision['profiles']}
    for capo in decision['review_capos']:
        parts.append(f'{position(capo)}的试排改到 {MAX_EDITS} 个伴奏音后仍有冲突。')
        if capo in profiles and selected in profiles:
            parts.append(f'按唱段原和弦估算，{position(capo)}有 {profiles[capo]["wide"]} 处大横按，'
                         f'{position(selected)}有 {profiles[selected]["wide"]} 处。')
    if decision['review_capos']:
        parts.append('请决定采用本谱的夹位，还是保留原先的夹位并另改冲突处。')
    return ''.join(parts)


def arrangement_report(guitar, vocal):
    from beat_phase_alignment import display_measure
    rows = [choice_summary(guitar)]
    if not rows[0]:
        return []
    bars = vocal.get('timing',{}).get('measure_timeline',[])
    names = ('C','C♯','D','E♭','E','F','F♯','G','A♭','A','B♭','B')
    actual = {n['id']:n for n in guitar['notes']}
    def where(t, include_beat=True):
        for b in bars:
            if b['start_tick'] <= t < b['end_tick']:
                label = display_measure(vocal,b['number'])
                bar = '弱起小节' if label == '弱起' else f'第 {label} 小节'
                beat = 1 + (t-b['start_tick']) / (PPQ*4/b['meter'][1])
                return f'{bar}第 {beat:g} 拍' if include_beat else bar
        return f'距谱首 {t/PPQ:g} 个四分音符处'
    for edit in guitar.get('local_filling_edits', []):
        n = edit['original_note']
        duration = (n['end_tick']-n['start_tick']) / PPQ
        pitch = names[n['pitch_midi']%12]+str(n['pitch_midi']//12-1)
        if edit['action']=='omit':
            rows.append(f'{where(n["start_tick"])}，省去自动补的 {pitch}，原长为 {duration:g} 个四分音符。')
        else:
            detail = f'{where(n["start_tick"])}，试排时保留自动补音 {pitch} 的起音，在{where(edit["end_tick"])}提前松开。'
            if n['id'] in actual:
                midi = actual[n['id']]['pitch_midi']
                detail += f'成谱在这里写作 {names[midi%12]}{midi//12-1}。'
            rows.append(detail)
    failed = guitar['initial_joint_feasibility']['failed_attempts']
    seen = set()
    for attempt in failed:
        tick = attempt.get('failed_tick_at_maximum_fret')
        key = attempt['initial_capo'], tick
        if tick is None or key in seen:
            continue
        seen.add(key)
        roles = {'instrumental_melody':'旋律','bass':'低音','harmony':'和声音'}
        tones = '、'.join(roles.get(n['role'],'伴奏')+' '+names[n['pitch']%12]+str(n['pitch']//12-1)
                         for n in attempt.get('active_notes',[]))
        parts = f'试排夹位 {key[0]} 品时，{where(tick)}遇到困难。'
        if tones:
            parts += '当时安排的音有'+tones+'。'
        others = [where(t) for t in attempt.get('conflict_ticks',[]) if t != tick]
        if others:
            parts += '不同指法还在'+'、'.join(others)+'遇到冲突。'
        if attempt.get('melody_range_conflict'):
            parts += '单弹主旋律，整句也无法在同一八度内排下。'
        rows.append(parts)
    from itertools import groupby
    notes = sorted((n for n in guitar['notes'] if n.get('source_request_pitch_midi') is not None),
                   key=lambda n:n['start_tick'])
    for (section,shift), group in groupby(notes, key=lambda n:(
            n.get('source_backbone_section_id'), n['pitch_midi']-n['source_request_pitch_midi'])):
        passage = list(group)
        if shift and shift % 12 == 0:
            direction = '低' if shift < 0 else '高'
            rows.append(f'从{where(passage[0]["start_tick"])}到{where(passage[-1]["end_tick"]-1,False)}，'
                        f'{len(passage)} 次吉他旋律拨弦比原声旋律{direction} {abs(shift)//12} 个八度。')
    return rows
