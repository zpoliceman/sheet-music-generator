"""演奏时间上的右手动作与技巧。只读取工程，手选的覆盖范围采用左闭右开区间。"""
from bisect import bisect_right

SILENT = frozenset(('air', 'hold', 'stop'))
TECHNIQUES = frozenset(('hammer_on', 'pull_off', 'slide'))


def _span(event):
    return event['start_tick'], event['start_tick'] + event['action_span_ticks']


def _merge(intervals):
    result = []
    for a, b in sorted(intervals):
        if b <= a:
            raise ValueError(f'右手动作区间无效 {a}–{b}')
        if result and result[-1][1] >= a:
            result[-1] = (result[-1][0], max(b, result[-1][1]))
        else:
            result.append((a, b))
    return result


def outside_intervals(actions, intervals, measures=()):
    """覆盖前开始的拨弦只缩短动作占时。已被覆盖的起音不能在边界重新发声。"""
    ranges = _merge(intervals)
    starts = [a for a, _ in ranges]
    result = []
    for event in actions:
        if event.get('measure') in measures:
            continue
        tick, end = _span(event)
        i = bisect_right(starts, tick)
        if i and ranges[i-1][1] > tick:
            continue
        if i < len(starts) and starts[i] < end:
            event = dict(event, action_span_ticks=starts[i]-tick)
        result.append(event)
    return result


def _merged_actions(guitar):
    selected = guitar.get('selected_pattern_actions', ())
    defaults = guitar.get('default_pattern_actions', ())
    if selected and defaults:
        # The region also covers silence before the first or after the last gesture.
        intervals = [(r['start_tick'], r['end_tick']) for r in guitar.get('notation_regions', ())
                     if r.get('reason') == 'explicit_selection']
        intervals.extend(_span(e) for e in selected)
        measures = {e['measure'] for e in selected if e.get('measure') is not None}
        defaults = outside_intervals(defaults, intervals, measures)
    return sorted([*defaults, *selected], key=lambda e: e['start_tick'])


def _check_links(events, notes, label):
    for e in events:
        ids = e.get('note_ids', ())
        if len(set(ids)) != len(ids):
            raise ValueError(f'{label}重复引用音符 {e.get("id")}')
        for identity in ids:
            if identity not in notes or notes[identity]['start_tick'] != e['start_tick']:
                raise ValueError(f'{label}引用的音符缺失或起音不符 {identity}')


def effective_actions(guitar):
    """返回按起音排序的生效动作。遇到悬空引用直接拒绝，避免静默丢音。"""
    events = _merged_actions(guitar)
    if events:
        _check_links(events, {n['id']: n for n in guitar.get('notes', ())}, '右手动作')
        ids = [e['id'] for e in events if 'id' in e]
        if len(ids) != len(set(ids)):
            raise ValueError('重复右手动作编号')
    return events


def action_index(guitar):
    """供整行绘图等批量查询复用。索引只属于这一次读取，避免编辑后命中旧引用。"""
    return {i: e for e in effective_actions(guitar) for i in e.get('note_ids', ())}


def effective_action_for_note(guitar, note_id, *, index=None):
    """批量读取可传入本次 action_index(guitar) 的结果，每个音只查一次字典。"""
    return (action_index(guitar) if index is None else index).get(note_id)


def _valid_pair(t, notes):
    a, b = notes.get(t.get('from_note_id')), notes.get(t.get('to_note_id'))
    if not a or not b or t.get('kind') not in TECHNIQUES or a is b:
        return False
    if (a['string'] != b['string'] or a['end_tick'] != b['start_tick']
            or not a['start_tick'] < b['start_tick'] < b['end_tick']):
        return False
    fields = dict(string=a['string'], from_fret=a['fret'], to_fret=b['fret'],
                  start_tick=a['start_tick'], target_tick=b['start_tick'],
                  from_finger=a.get('finger'), to_finger=b.get('finger'))
    return all(k not in t or t[k] == value for k, value in fields.items())


def effective_techniques(guitar):
    notes = {n['id']: n for n in guitar.get('notes', ())}
    return sorted((t for t in guitar.get('instrumental_techniques', ()) if _valid_pair(t, notes)),
                  key=lambda t: notes[t['from_note_id']]['start_tick'])


def technique_endpoint_note_ids(guitar):
    return {t[k] for t in effective_techniques(guitar) for k in ('from_note_id', 'to_note_id')}


def project_legato(guitar, notes):
    """Apply legato to a private playback copy after choosing its base velocities."""
    if not guitar.get('instrumental_techniques'):
        return notes
    # A folded second pass can share the first note ID. Match the actual
    # chronological tick, string and fret rather than that ID.
    result = [dict(n) for n in notes]
    played = {(n['start_tick'], n['string'], n['fret']): n for n in result}
    for t in performance_layers(guitar)[1]:
        if t.get('right_hand_reattack'):
            continue
        left = played.get((t['start_tick'], t['string'], t['from_fret']))
        right = played.get((t['target_tick'], t['string'], t['to_fret']))
        if not left or not right or left['end_tick'] != right['start_tick'] or right.get('melody_accent'):
            raise ValueError(f'实响技巧端点或重音不符 {t["from_note_id"]}')
        left['legato_out'] = right['legato_in'] = t['kind']
        right['velocity'] = max(1,round(left['velocity'] * (.82 if t['kind'] != 'slide' else .85)))
    return result


def swept_note_ids_effective(guitar):
    return {i for e in effective_actions(guitar) if e['kind'] == 'strum' for i in e['note_ids']}


def instrumental_strum_velocity(action):
    """器乐扫弦的强拍、弱拍与上挑各占独立的力度范围。"""
    delta = {'p': -4, 'mp': -2, 'mf': 0, 'f': 4}.get(action.get('dynamic'), 0)
    return (59 if action['direction']=='up' else 82 if action.get('strong') else 72) + delta


def action_velocity(action, role):
    """同一动作的 MIDI 力度。强拍下扫上限 84，给人声和器乐重音留出余量。"""
    level = {'p':-10, 'mp':-4, 'mf':2, 'f':8}.get(action.get('dynamic'),0)
    if action['kind']=='strum':
        if action.get('source_scope') == 'instrumental':
            return instrumental_strum_velocity(action)
        base = 55 if action['direction']=='up' else 76 if action.get('strong') else 66
    elif action['kind']=='pinch':
        base = 63
    else:
        base = 68 if role=='bass' else 54
    return base+level


def validate_effective_bindings(guitar):
    """验收同时检查底表。即使手选遮住了旧动作，也不能留下指向已删除音符的引用。"""
    notes = {n['id']: n for n in guitar.get('notes', ())}
    if len(notes) != len(guitar.get('notes', ())):
        raise ValueError('吉他音符编号重复')
    defaults = guitar.get('default_pattern_actions', ())
    selected = guitar.get('selected_pattern_actions', ())
    if 'default_right_hand_plan' in guitar:
        plan = guitar['default_right_hand_plan']
        if not isinstance(plan, dict) or not plan.get('version'):
            raise ValueError('默认右手计划缺少版本')
    for e in (*defaults, *selected):
        if (not e.get('id') or not e.get('kind') or type(e.get('start_tick')) is not int
                or type(e.get('action_span_ticks')) is not int or e['action_span_ticks'] <= 0):
            raise ValueError('右手动作缺少编号、种类、起音拍位或正整数时长')
    _check_links(defaults, notes, '默认动作')
    attacks = guitar.get('attack_events', ())
    _check_links(attacks, notes, '起音事件')
    if any(not e.get('note_ids') or e.get('kind') in SILENT for e in attacks):
        raise ValueError('起音事件必须包含实响音符')
    events = effective_actions(guitar)
    used = set()
    manual = {e['id'] for e in selected}
    manual_links = {i: e['id'] for e in selected for i in e.get('note_ids', ())}
    default_links = {i: e['id'] for e in defaults for i in e.get('note_ids', ())}
    for n in notes.values():
        if n.get('default_action_id') and default_links.get(n['id']) != n['default_action_id']:
            raise ValueError(f'默认音符没有匹配的默认动作 {n["id"]}')
        if n.get('selection_action_id') and manual_links.get(n['id']) != n['selection_action_id']:
            raise ValueError(f'手选音符没有匹配的手选动作 {n["id"]}')
    ends = {}
    for e in events:
        tick, end = _span(e)
        chosen = e['id'] in manual
        if end <= tick or ends.get(not chosen, tick) > tick:
            raise ValueError(f'右手动作时长无效或默认与手选重叠 {tick}')
        ends[chosen] = max(ends.get(chosen, end), end)
        ids = e.get('note_ids', ())
        strings = [notes[i]['string'] for i in ids]
        if (e['kind'] not in SILENT | {'strum', 'pinch', 'pluck'}
                or bool(ids) == (e['kind'] in SILENT) or len(set(strings)) != len(strings)
                or any(not 1 <= s <= 6 for s in strings)
                or strings != e.get('strings', []) or used.intersection(ids)):
            raise ValueError(f'右手动作与发声弦组不符 {e["id"]}')
        if e['kind'] == 'strum' and (e.get('direction') not in ('up', 'down') or len(strings) < 2
                or strings != sorted(strings, reverse=e['direction'] == 'down')):
            raise ValueError(f'扫弦方向与弦序不符 {tick}')
        used.update(ids)
    techniques = guitar.get('instrumental_techniques', ())
    identities = [t['id'] for t in techniques if 'id' in t]
    if len(identities) != len(set(identities)):
        raise ValueError('技巧编号重复')
    effective = effective_techniques(guitar)
    if len(effective) != len(techniques):
        raise ValueError('击勾滑弦端点缺失、弦品或指号不符、两音没有无缝相接')
    # Historical melody events were stored as onset groups even for notes sounded by the left hand.
    from accompaniment_policy import uses_v311_plan, uses_v312_plan

    policy = guitar.get('default_right_hand_policy_version')
    legacy = policy is not None and not uses_v311_plan(policy)
    attack_links = {i for e in attacks for i in e['note_ids']
                    if not (legacy and e.get('onset_origin') == 'instrumental_arrangement_v2')}
    targets = set()
    for technique in effective:
        if technique.get('right_hand_reattack'):
            continue
        ident = technique['to_note_id']
        if ident in targets:
            raise ValueError(f'左手连音目标有多个来源 {ident}')
        if (ident in default_links or ident in manual_links or ident in attack_links
                or any(k in notes[ident] for k in ('default_action_id', 'selection_action_id'))):
            raise ValueError(f'左手连音目标同时绑定了右手动作 {ident}')
        targets.add(ident)
    if uses_v311_plan(policy):
        sources = {n['id'] for n in notes.values() if 'source_picking_ref' in n or 'source_recovery_ref' in n}
        if sources - (targets | (default_links.keys() & attack_links)):
            raise ValueError('协议 8 发声音符缺少拨弦或左手技巧')
    if uses_v312_plan(policy):
        from default_guitar_song_plan_v28 import is_piano_adaptation

        adapted = {n['id'] for n in notes.values() if is_piano_adaptation(n)}
        if adapted & (sources | targets) or adapted - (default_links.keys() & attack_links):
            raise ValueError('协议 9 钢琴移植音缺少独立的吉他拨弦绑定')
    return dict(valid=True, actions=len(events), attacks=len(attacks), techniques=len(techniques))


def performance_measure_signature(project, bar, guitar=None):
    """比较印刷小节时保留延音进出、手势与跨小节技巧，去掉绝对编号和绝对时间。"""
    if guitar is None:
        guitar = project['arrangements']['guitar']
    a, z = bar['start_tick'], bar['end_tick']
    meter = bar.get('meter') or project.get('accepted_vocal_project', {}).get('timing', {}).get('meter', (4, 4))
    notes = {n['id']: n for n in guitar['notes']}
    sounds = sorted((n['start_tick']-a, n['string'], n['fret'], n['end_tick']-a)
                    for n in notes.values() if n['start_tick'] < z and n['end_tick'] > a)
    actions = sorted((e['start_tick']-a, e['action_span_ticks'], e['kind'], e.get('direction') or '',
                      tuple(e.get('strings', ())), str(e.get('dynamic', '')), e.get('token',''),
                      e.get('pattern_id',''), bool(e.get('strong')))
                     for e in effective_actions(guitar) if e['start_tick'] < z and _span(e)[1] > a)
    techniques = []
    for t in effective_techniques(guitar):
        left, right = notes[t['from_note_id']], notes[t['to_note_id']]
        if left['start_tick'] < z and right['start_tick'] >= a:
            techniques.append((left['start_tick']-a, right['start_tick']-a, t['kind'], left['string'],
                               left['fret'], right['fret'], left.get('finger'), right.get('finger'),
                               bool(t.get('right_hand_reattack'))))
    return (tuple(meter), z-a, bool(bar.get('pickup')), tuple(sounds), tuple(actions), tuple(sorted(techniques)))


def repeat_signature(project, bar):
    """保留无动作旧谱的首遍复用规则。有动作时连同实际延音、技巧一起比较。"""
    guitar = project['arrangements']['guitar']
    if not any(guitar.get(k) for k in ('default_pattern_actions','selected_pattern_actions','instrumental_techniques')):
        return ()
    signature = performance_measure_signature(project,bar,guitar)
    return signature if signature[4] or signature[5] else ()


def relative_rows(rows, start, end):
    out = []
    for row in rows:
        if start <= row['start_tick'] < end:
            event = dict(row)
            event['at'] = event.pop('start_tick') - start
            if 'target_tick' in event:
                event['target_at'] = event.pop('target_tick') - start
            out.append(event)
    return out


def display_layers(actions, techniques, start, end):
    """演奏表会逐字段比较共用格。只写相对演奏信息，绝对编号留在整曲动作表。"""
    def relative(rows, keys):
        return [{k: e[k] for k in keys if k in e} for e in relative_rows(rows, start, end)]
    return (relative(actions, ('at', 'kind', 'action_span_ticks', 'strings', 'direction', 'token', 'dynamic',
                               'strong', 'pattern_id')),
            relative(techniques, ('at', 'target_at', 'kind', 'string', 'from_fret', 'to_fret',
                                  'from_finger', 'to_finger', 'right_hand_reattack')))


def performance_layers(guitar):
    notes = {n['id']: n for n in guitar['notes']}
    techniques = []
    for t in effective_techniques(guitar):
        a, b = notes[t['from_note_id']], notes[t['to_note_id']]
        techniques.append(dict(t, start_tick=a['start_tick'], target_tick=b['start_tick'],
                               string=a['string'], from_fret=a['fret'], to_fret=b['fret']))
    if len(techniques) != len(guitar.get('instrumental_techniques', ())):
        raise ValueError('技巧端点无法绑定到当前演奏音符')
    return effective_actions(guitar), techniques
