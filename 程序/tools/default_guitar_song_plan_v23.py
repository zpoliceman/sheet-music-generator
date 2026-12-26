"""v2.2 决定哪些演唱窗可以扫弦，v2.3 只转录这些窗中的真实攻击。"""
from accompaniment_analysis import SongClock
from accompaniment_policy import locked, uses_precise_plan
from harmony_v2_guitar import _digest
from harmony_v2_playability import protected_indices
import default_guitar_song_plan_v22 as qualification
import strum_transcription_evidence as evidence
import strum_transcription_solver as solver

POLICY_VERSION = 'v2.3'


def recognition_config_digest():
    return _digest([POLICY_VERSION,qualification.recognition_config_digest(),solver.RULES,evidence.config_digest()])


def window_source(project, *, protected_ticks=None):
    """用初次被替换拨弦的起止重建资格窗口。空小节也保留原始编辑范围。"""
    g = project['arrangements']['guitar']
    plan = g.get('default_right_hand_plan',{})
    if plan.get('policy_version')!=POLICY_VERSION:
        return project,set()
    if protected_ticks is None:
        protected = protected_indices(project)
        keep = {n.get('default_action_id') for i,n in enumerate(g['notes']) if i in protected or locked(g,n)}
    else:
        keep = {n.get('default_action_id') for n in g['notes'] if n['start_tick'] in protected_ticks}
    removed = {n['id'] for n in g['notes'] if n.get('source')=='default_right_hand_v2'
               and n.get('default_action_id') and n['default_action_id'] not in keep}
    notes = [n for n in g['notes'] if n['id'] not in removed]
    anchors = list(plan['editable_onsets'])
    for b in project['harmony_v2']['measures']:
        t = b['start_tick']
        if any(a<t and t+120<=z for old in plan['bar_assignments'] for a,z in old['ranges']):
            anchors.append([t,t+120])
    notes.extend(dict(id=('window',i),start_tick=a,end_tick=z,role='harmony',section='vocal')
                 for i,(a,z) in enumerate(anchors))
    view = dict(g,notes=notes,default_pattern_actions=[a for a in g['default_pattern_actions'] if not removed.intersection(a.get('note_ids',()))])
    return dict(project,arrangements=dict(project['arrangements'],guitar=view)),removed


def plan_song(project,bars,library,digest,vocal_strum_evidence,*,strum_evidence,split_windows=None):
    evidence.validate_evidence(strum_evidence,project['shared_analysis'],vocal_strum_evidence)
    plan = qualification.plan_song(project,bars,library,digest,vocal_strum_evidence,split_windows=split_windows)
    for b in plan['bar_assignments']:
        key = b['pattern_id']
        if library[key].strum:
            b.update(realization_kind='transcribed_strum',reference_pattern_id=key,pattern_id='TRANSCRIBED_STRUM')
        else:
            b['realization_kind'] = 'template'
    plan.update(policy_version=POLICY_VERSION,recognition_config_digest=recognition_config_digest(),
                vocal_strum_evidence_digest=vocal_strum_evidence['digest'],strum_evidence_digest=strum_evidence['digest'])
    return plan


def realize(project,plan,windows,record):
    shared = project['shared_analysis']
    clock = SongClock(project['accepted_vocal_project'])
    plan['editable_onsets'] = sorted([list(pair) for pair in
        {(n['start_tick'],n['end_tick']) for _,_,old in windows for n in old}])
    selected = [(b,segments) for b,segments,_ in windows if b['realization_kind']=='transcribed_strum']
    textures = shared.get('measure_textures',())
    precise = uses_precise_plan(plan.get('policy_version'))
    gate = None
    if precise:
        snapshot = project['accompaniment_v38']
        gate = dict(timeline_v38=snapshot['plan']['gate'],terminal_start_us=snapshot['plan']['terminal_start_us'],
                    quiet_us=snapshot['observations'].get('quiet_us', ()))
    slots = solver.project(record,clock,textures,gate=gate)
    inputs = [(solver.context(b,shared),segments) for b,segments in selected]
    actions,notes,_ = solver.solve(inputs,slots,clock,precise=precise)
    result = {b['measure']:([],[]) for b,_ in selected}
    index = {}
    for e in actions:
        result[e['measure']][0].append(e)
        index[e['id']] = e['measure']
    for n in notes:
        result[index[n['default_action_id']]][1].append(n)
    for b,_ in selected:
        coverage = record['coverage']
        b['confirmed_stop'] = not result[b['measure']][0] and all(
            coverage['start_us']<=round(clock.seconds(a)*evidence.US)
            and round(clock.seconds(z)*evidence.US)<=coverage['end_us'] for a,z in b['ranges'])
    return result

def include_transition(plan,item):
    """在冻结的资格计算完成后登记实际演奏范围，保留准入分母和原始编辑锚点。"""
    bars = plan['bar_assignments']
    start,end = item['incoming']
    a,z = item['outgoing']
    anchor = next(b for b in bars if b['ranges'][0][0]==z)
    if any(e['start_tick']>=a for e in item['gestures']):
        anchor['ranges'][0][0] = a
        anchor['confirmed_stop'] = False
    first = item['gestures'][0]
    row = next((b for b in bars if b['measure']==first['measure']),None)
    if not row:
        bar = item['bar']
        from default_guitar_patterns import meter_name
        row = dict(anchor,measure=first['measure'],start_tick=bar['start_tick'],end_tick=bar['end_tick'],
                   full=False,pickup=bool(bar.get('pickup')),meter=meter_name(bar['meter']),ranges=[],
                   confirmed_stop=False,cadence=False,local_grip_fallback=False,
                   continuity_reason='interlude_transition')
        bars.append(row)
        plan['strum_bar_count'] += 1
    row['ranges'].append([start,end])
    row['ranges'].sort()
    bars.sort(key=lambda b:b['start_tick'])
    plan.setdefault('interlude_transitions',[]).append(dict(section_id=item['section_id'],
        incoming=[start,end],outgoing=[a,z],action_ids=[e['id'] for e in item['gestures']]))
