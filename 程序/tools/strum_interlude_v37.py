"""3.7 短间奏的声部复核和演唱字尾交接。只在本次纯扫弦确认后应用。"""
from collections import Counter
from statistics import median

from accompaniment_policy import locked, uses_precise_plan, uses_shared_plan, uses_transcribed_strum
from default_guitar_patterns import meter_name
from guitar_complete_grip_motion import PROTECTED,locked_note_ids
from harmony_v2_playability import protected_indices
from instrumental_fingerstyle_v2 import containing
from instrumental_pure_strum import _chord_tones,_grip
from voice_decomposition_v3 import _onset_clusters
import strum_transcription_solver as solver
import strum_effective_gate as gates

RULES = dict(version=1,max_measures=2,min_pairs=.85,min_triples=.55,min_block=.80,
             min_match=.75,min_guitar=.35,min_adjusted=.70,max_pan_gap=.16,
             min_guitar_groups=.70,max_keyboard_only=.20,min_repeated=3,max_offset_seconds=.035)
RECHECK = {'non_guitar','stepwise','lead_steps'}


def _guitar(n):
    return n.get('family')=='guitar' or n.get('program') in range(24,32)


def short_strum(section,ir,original,final,chords,bars,clock):
    """额外共振只计入局部判定。原始多乐器分母、声部和主旋律事件保持原样。"""
    sid = section['section_id']
    if section['kind']!='interlude' or section.get('section_status')!='analyzed_active':
        return None
    for row in (original,final):
        m = row['metrics']
        if (set(row['reasons'])-RECHECK or m['stream_mode']!='unified_guitar'
                or m['manual'] or m['stereo_separated'] or m['rescued']
                or not 1<=m['measure_count']<=RULES['max_measures']
                or m['share_ge2']<RULES['min_pairs'] or m['share_ge3']<RULES['min_triples']
                or m['block_share']<RULES['min_block'] or m['chord_match']<RULES['min_match']
                or m['guitar_share']<RULES['min_guitar']):
            return None
    local = [b for b in bars if b['start_tick']<section['end_tick'] and section['start_tick']<b['end_tick']]
    if not 1<=len(local)<=RULES['max_measures']:
        return None
    lead = [n for n in ir.get('lead_voice',()) if n['section_id']==sid]
    pitches = sorted({n['pitch_midi'] for n in lead})
    if (not pitches or len(pitches)>2 or pitches[-1]-pitches[0]>2
            or not all(_guitar(n) for n in lead)):
        return None
    notes = lead+[n for n in ir.get('inner_voices',()) if n['section_id']==sid]
    if any(n.get('is_drum') or n.get('percussive_artifact') or n.get('motif_id') for n in notes):
        return None
    strings = [n for n in notes if _guitar(n)]
    keys = [n for n in notes if not _guitar(n)]
    if any(not any(n['pitch_midi']!=m['pitch_midi'] and abs(n['start_seconds']-m['start_seconds'])<=.048
                   for m in notes) for n in lead):
        return None
    voices = {(n.get('family'),n.get('program')) for n in keys}
    if len(voices)>1 or any(f not in ('organ','piano') for f,_ in voices):
        return None
    center = median(n.get('pan',0.) for n in strings)
    if any(abs(n.get('pan',0.)-center)>RULES['max_pan_gap'] for n in notes):
        return None
    groups = _onset_clusters([dict(start=n['start_seconds'],pitch=n['pitch_midi'],event=n) for n in notes])
    if len(groups)<6:
        return None
    paired,unpaired,common = [],[],Counter()
    guitar_groups = 0
    for group in groups:
        guitar = [x['event'] for x in group if _guitar(x['event'])]
        other = [x['event'] for x in group if not _guitar(x['event'])]
        if guitar:
            guitar_groups += 1
        if not other:
            continue
        t = round(clock.tick(group[0]['start'])/solver.GRID)*solver.GRID
        tones = _chord_tones(containing(chords,t))
        if any(n['pitch_midi']%12 not in tones for n in other):
            return None
        if guitar:
            if any(min(abs(n['start_seconds']-g['start_seconds']) for g in guitar)
                   >RULES['max_offset_seconds'] for n in other):
                return None
            paired.extend(other)
            common.update({n['pitch_midi'] for n in other})
        else:
            unpaired.append(other)
    if guitar_groups<len(groups)*RULES['min_guitar_groups'] or len(unpaired)>len(groups)*RULES['max_keyboard_only']:
        return None
    # 少量只有键盘标签的簇不计作吉他。只容许吉他仍在发声、且重复此前同步
    # 出现的同一对八度共振音。孤立触键、不同音区的新线条和分离声像均保留原编配。
    for group in unpaired:
        start = min(n['start_seconds'] for n in group)
        recurring = {n['pitch_midi'] for n in group if common[n['pitch_midi']]>=RULES['min_repeated']}
        if (not any(p+12 in recurring for p in recurring)
                or not any(n['start_seconds']<=start<n.get('end_seconds',n['start_seconds']) for n in strings)
                or any(n['pitch_midi'] not in recurring and len(n.get('views',()))!=1 for n in group)):
            return None
    adjusted = (len(strings)+len(paired))/len(notes)
    if adjusted<RULES['min_adjusted']:
        return None
    return dict(lead_pitches=pitches,group_count=len(groups),guitar_groups=guitar_groups,
                guitar_notes=len(strings),total_notes=len(notes),coincident_notes=len(paired),
                coincident_ids=[n.get('event_id') for n in paired],unpaired_groups=len(unpaired),
                adjusted_guitar_share=adjusted,original_reasons=sorted(original['reasons']))

def _overlaps(note,a,z):
    return note['start_tick']<z and a<note['end_tick']


def _reviewed(g,n):
    return (locked(g,n) or n['id'] in locked_note_ids(g)
            or any(n.get(k) for k in ('motif_id','recovered_by','rescue_verified','verified_attack',
                                      'source_voice_id','voice_realization_group','voice_source_claim_ids',
                                      'source_request_id','source_request_ids','default_action_id')))


def _replaceable(g,n,s,protected,chords):
    if _reviewed(g,n) or n.get('source')!='other':
        return False
    if n.get('role') in ('harmony','bass'):
        return n['id'] not in protected and not any(n.get(k) for k in (*PROTECTED,'melody_accent'))
    # 仅接管属于已确认纯扫弦段的自动骨干请求。保留声部声明、锁定或非和弦的独立主音。
    return (n.get('role')=='instrumental_melody' and n.get('source_melody_id')
            and n.get('source_backbone_section_id')==s['section_id']
            and s['start_tick']<=n['start_tick']<s['end_tick']
            and n.get('source_request_pitch_midi') is not None
            and n['source_request_pitch_midi']%12==n['pitch_midi']%12
            and n['pitch_midi']%12 in _chord_tones(containing(chords,n['start_tick'])))


def _partners(plan,begin,end,*,timeline=(),max_gap=0):
    rows = plan.get('bar_assignments',())
    left = [b for b in rows if b['ranges'][-1][1]<=begin]
    right = [b for b in rows if b['ranges'][0][0]>=end]
    if not left or not right:
        return None
    a,b = left[-1],right[0]
    if any(x.get('realization_kind')!='transcribed_strum' for x in (a,b)) or b.get('confirmed_stop'):
        return None
    if not a.get('confirmed_stop'):
        return a,b
    if (not uses_precise_plan(plan.get('policy_version')) or not any(r['state']=='active' and r['start_tick']<=begin<r['end_tick']
                                                     for r in timeline)):
        return None
    closed = [r for r in timeline if r['state'] in ('ambient_rest','ringout')]
    for prior in reversed(left):
        if prior.get('realization_kind')!='transcribed_strum' or begin-prior['end_tick']>max_gap:
            break
        if not prior.get('confirmed_stop'):
            return prior,b
        # A partially editable bar is still a break only if the full bar is closed.
        x,z = prior['start_tick'],prior['end_tick']
        if sum(max(0,min(z,r['end_tick'])-max(x,r['start_tick'])) for r in closed)!=z-x:
            break
    return None


def _lyric_end(s,vocal,gate):
    start = s['start_tick']
    overlap = [n for n in vocal.get('quantized_notes',()) if n.get('lyric_index') is not None
               and n['start_tick']<start<n['end_tick']]
    if not overlap:
        return None
    end = max(n['end_tick'] for n in overlap)
    windows = [r['start_tick'] for r in gate['allowed_onset_intervals']
               if r.get('section_id')==s['section_id']]
    if not windows or end>=s['end_tick'] or min(windows)<end:
        return None
    return end


class Transitions:
    """先在副本上计算候选，只有器乐段实际通过演奏和门控校验，才一次性接管两侧。"""

    def __init__(self,project,spans,manual,fixed,*,reentry_sections=None):
        self.g = project['arrangements']['guitar']
        self.voice = project['accepted_vocal_project']
        self.shared = project['shared_analysis']
        self.plan = self.g.get('default_right_hand_plan',{})
        self.protected = {self.g['notes'][i]['id'] for i in protected_indices(project)}
        self.spans,self.manual,self.fixed = spans,manual,fixed
        self.accepted = []
        self.retired = set()
        self.reentry_sections = reentry_sections

    def propose(self,s,bars,clock,chords,slots,gate):
        if s['kind']!='interlude' or not uses_transcribed_strum(self.plan.get('policy_version')):
            return None
        a,z = s['start_tick'],s['end_tick']
        first,last = containing(bars,a),containing(bars,z-1)
        if not first or not last:
            return None
        prior = next((v for v in self.shared['sections'] if v['kind']=='vocal' and v['end_tick']==a),None)
        following = next((v for v in self.shared['sections'] if v['kind']=='vocal' and v['start_tick']==z),None)
        stop = _lyric_end(s,self.voice,gate)
        if not prior or not following or not stop or stop>first['end_tick']:
            return None
        begin = max(prior['start_tick'],first['start_tick'])
        distance = 3*(first['end_tick']-first['start_tick'])
        may_restart = self.reentry_sections is None or s['section_id'] in self.reentry_sections
        partners = _partners(self.plan,begin,z,timeline=gate.get('timeline_v38',()) if may_restart else (),max_gap=distance)
        if not partners or a-begin<solver.GRID:
            return None
        left,right = partners
        if begin-left['end_tick']>distance:
            return None
        if right['start_tick']!=last['start_tick'] or right['ranges'][0][0]>following['end_tick']:
            return None
        resume = right['ranges'][0][0]
        if any(x<resume and begin<y for x,y in self.manual):
            return None
        if any(e['start_tick']<resume and begin<e['start_tick']+e['action_span_ticks']
               for e in self.g.get('default_pattern_actions',())):
            return None
        if any(begin<c['start_tick']<resume for c in self.g.get('configuration',{}).get('capo_segments',())):
            return None
        stale = [n for n in self.fixed if _overlaps(n,begin,resume)]
        if any(n['id'] in self.retired or not _replaceable(self.g,n,s,self.protected,chords)
               or not (begin<=n['start_tick']<stop and n['end_tick']<=z
                       or z<=n['start_tick']<n['end_tick']<=resume) for n in stale):
            return None
        if any(_overlaps(r,begin,stop) or _overlaps(r,z,resume)
               for k in (*gates.VETO,'ringout_intervals') for r in gate.get(k,())
               if k!='ringout_intervals' or self.plan['policy_version']=='v2.3'):
            return None
        if any(r.get('motif_id') and _overlaps(r,begin,resume) for r in gate['allowed_onset_intervals']):
            return None
        spans = [(first,begin,stop)]
        if resume-z>=solver.GRID:
            spans.append((last,z,resume))
        windows = []
        for bar,x,y in spans:
            segments = [(max(x,c['start_tick']),min(y,c['end_tick']),c) for c in chords if _overlaps(c,x,y)]
            if not segments or any(not _grip(c,t,self.g) for t,_,c in segments):
                return None
            ctx = dict(bar,measure=bar['number'],meter=meter_name(bar['meter']),dynamic=right['dynamic'])
            # 清唱后的短起扫窗独立测强弱。返回唱段时保留整节参照，防止把单音残片放大。
            if x==begin:
                ctx.update(start_tick=x,end_tick=y)
            windows.append((solver.context(ctx,self.shared),segments))
        gestures,notes,_ = solver.solve(windows,slots,clock,precise='terminal_start_us' in gate)
        if uses_shared_plan(self.plan['policy_version']) and 'timeline_v38' in gate:
            from accompaniment_plan_v38 import allowed
            if any(not allowed(gate['timeline_v38'],e['start_tick']+4*abs(s-e['strings'][0]))
                   for e in gestures for s in e['strings']):
                return None
        if not gestures or gestures[0]['start_tick']!=begin or gestures[0]['evidence_tier']!='strong':
            return None
        if not any(a<=e['start_tick']<stop for e in gestures):
            return None
        if any(n['start_tick']>=z for n in stale) and not any(e['start_tick']>=z for e in gestures):
            return None
        removed = {n['id'] for n in stale}
        blocked = [*self.spans,*self.manual]
        blocked += [(n['start_tick'],n['end_tick']) for n in self.fixed
                    if n['id'] not in removed and n['id'] not in self.retired]
        blocked += [(e['start_tick'],e['start_tick']+e['action_span_ticks'])
                    for e in self.g.get('default_pattern_actions',())]
        from instrumental_arrangement_v2 import _merge
        return dict(section_id=s['section_id'],incoming=[begin,stop],outgoing=[z,resume],bar=first,
                    removed=sorted(removed),gestures=gestures,notes=notes,blocked=_merge(blocked))

    def confirm(self,proposal,first,gate):
        # 首个器乐扫弦前可保留同指型的自然延音。只延长已拨响的弦，禁入窗内不新增攻击。
        stop = proposal['incoming'][1]
        last = max((e for e in proposal['gestures'] if e['start_tick']<stop),key=lambda e:e['start_tick'])
        until = first['start_tick']
        if (last['chord_id']==first['chord_id'] and last['start_tick']+last['action_span_ticks']==stop
                and not any(_overlaps(r,stop,until) for r in gate['rest_intervals'])):
            last['action_span_ticks'] = until-last['start_tick']
            for n in proposal['notes']:
                if n['end_tick']==stop:
                    n['end_tick'] = until
                if n['default_action_id']==last['id']:
                    n['right_hand_duration_ticks'] = last['action_span_ticks']
        self.accepted.append(proposal)
        self.retired.update(proposal['removed'])

    def commit(self,fixed,replaced):
        from accompaniment_policy import vocal_planner
        include_transition = vocal_planner(self.plan['policy_version']).include_transition
        replaced.extend(n for n in fixed if n['id'] in self.retired)
        fixed[:] = [n for n in fixed if n['id'] not in self.retired]
        changes = []
        for item in self.accepted:
            gestures = item['gestures']
            fixed.extend(item['notes'])
            for e in gestures:
                e['transition_section_id'] = item['section_id']
                self.g['attack_events'].append(dict(e,stroke=e['direction'],right_hand_duration_source=e['source'],
                                                     right_hand_duration_ticks=e['action_span_ticks']))
            self.g['default_pattern_actions'].extend(gestures)
            include_transition(self.plan,item)
            changes.append(dict(section_id=item['section_id'],incoming=item['incoming'],outgoing=item['outgoing'],
                                removed_note_ids=item['removed'],action_ids=[e['id'] for e in gestures],
                                note_ids=[n['id'] for n in item['notes']]))
        return changes


def restore(g,changes):
    ids = {nid for c in changes for nid in c['note_ids']}
    actions = {eid for c in changes for eid in c['action_ids']}
    if any(n['id'] in ids and (locked(g,n) or n['id'] in locked_note_ids(g)) for n in g['notes']):
        raise ValueError('交界扫弦已锁定，不能重新分配')
    g['notes'] = [n for n in g['notes'] if n['id'] not in ids]
    for key in ('default_pattern_actions','attack_events'):
        g[key] = [e for e in g[key] if e.get('id') not in actions]

def verify_transitions(g,report,by_id,events):
    """用原始替换清单和谱面独立核对两个演唱窗口。"""
    changes = report.get('vocal_strum_transitions',[])
    actual = [e for e in g.get('default_pattern_actions',()) if e.get('transition_section_id')]
    plan = g.get('default_right_hand_plan',{}).get('interlude_transitions',[])
    if len(changes)!=len(plan) or len(actual)!=sum(len(c['action_ids']) for c in changes):
        raise ValueError('交界扫弦的动作或计划清单不完整')
    if not changes:
        return
    original = {n['id']:n for n in report['replay']['notes']}
    sections = {s['section_id']:s for s in report['pure_strum_sections']}
    for change,entry in zip(changes,plan):
        sid = change['section_id']
        s = sections.get(sid)
        a,z = change['incoming']
        x,y = change['outgoing']
        strokes = [e for e in actual if e['transition_section_id']==sid]
        if (not s or not a<s['start_tick']<z<x==s['end_tick']<=y
                or entry!={k:change[k] for k in ('section_id','incoming','outgoing','action_ids')}
                or [e['id'] for e in strokes]!=change['action_ids']
                or [i for e in strokes for i in e['note_ids']]!=change['note_ids']):
            raise ValueError('交界扫弦缺少已确认的纯扫弦段或演唱窗口')
        replaced = {n['id'] for n in s['replaced_by_pure_strum'] if n.get('transition_source')}
        for key in change['removed_note_ids']:
            n = original.get(key)
            if (not n or key in by_id or _reviewed(g,n) or n.get('source')!='other'
                    or not (a<=n['start_tick']<z or x<=n['start_tick']<y)
                    or n.get('role')=='instrumental_melody' and
                    (key not in replaced or n.get('source_backbone_section_id')!=sid)):
                raise ValueError('交界扫弦替换的旧音与原始声部不符')
        ids = set(change['note_ids'])
        if any(n['id'] not in ids and (a<=n['start_tick']<z or x<=n['start_tick']<y) for n in by_id.values()):
            raise ValueError('交界逐声扫弦窗中存在未归属的拨弦')
        for e in strokes:
            t = e['start_tick']
            end = t+e['action_span_ticks']
            if (not (a<=t<z or x<=t<y) or t%solver.GRID or end-t<solver.GRID
                    or not e['evidence_refs'] or e['source_scope']!='vocal'
                    or e['pattern_id']!='TRANSCRIBED_STRUM' or e['kind']!='strum'
                    or not any(all(event.get(k)==v for k,v in e.items()) for event in events[t])
                    or not any(d.get('chord_id')==e['chord_id'] and d['start_tick']<=t<end<=d['end_tick']
                               for d in g.get('fingering_diagrams',()))):
                raise ValueError('交界扫弦的录音依据、时值或可见指型不符')
