"""完整按法末攻击后的换把准备；只释放未发声的按指，绝不改音符。"""
from copy import deepcopy

POLICY={'version':1,'name':'release_unused_fingers_after_final_generated_attack',
    'scope':'new_stable_vocal_full_shapes_only','all_sounding_string_frets_preserved':True,
    'manual_locks_and_source_voices_excluded':True,'maximum_frets_per_second':24}
PROTECTED=('locked','_locked','lock_fingering','source_melody_id','source_voice_id',
    'voice_realization_group','voice_source_claim_ids','source_request_id','source_request_ids',
    'source_request_pitch_midi','source_backbone_section_id')

def locked_note_ids(guitar):
    return (set(guitar.get('manual_locked_note_ids',[]))|set(guitar.get('configuration',{}).get('locked_note_ids',[]))
        |set(guitar.get('initial_companion_register_protection',{}).get('pitch_locks',{}))
        |set(guitar.get('guitar_voice_plan',{}).get('articulation',{}).get('locked_ids',[])))

def release_tick(chart,notes,configuration,locked_ids=()):
    version=configuration.get('complete_grip_motion_version',0)
    if version not in (0,1) or type(version) is not int:raise ValueError('未知完整按法换把准备版本')
    if not version:return None
    explicit = (configuration.get('right_hand_shift_release') == 1 and
                chart.get('reason') in ('explicit_selection_actual_grip', 'explicit_selection_boundary_voicing_handover'))
    if not explicit and (chart.get('common_grip_preference_version')!=2 or not chart.get('stable_vocal_shape_key')):return None
    local=[n for n in notes if chart['start_tick']<=n['start_tick']<chart['end_tick']]
    if not local or any(chart.get(k) for k in PROTECTED):return None
    locked=set(locked_ids)|set(configuration.get('locked_note_ids',[]))
    provenance = 'selection_action_id' if explicit else 'stable_vocal_pattern_id'
    if any(n['id'] in locked or not n.get(provenance) or any(n.get(k) for k in PROTECTED) for n in local):return None
    if any(n['end_tick']>chart['end_tick'] for n in local):return None
    final=max(n['start_tick'] for n in local)
    return final if chart['start_tick']<final<chart['end_tick'] else None

def base_frets(chart,notes,active,tick,configuration,locked_ids=()):
    if not chart or not active:return {}
    final=release_tick(chart,notes,configuration,locked_ids)
    if final is not None and tick>=final:return {}
    return {int(s):f for s,f in chart['frets'].items()}

def derive(guitar):
    rows=[]
    for chart in guitar.get('fingering_diagrams',[]):
        tick=release_tick(chart,guitar['notes'],guitar['configuration'],locked_note_ids(guitar))
        if tick is None:continue
        active=sorted((n for n in guitar['notes'] if n['start_tick']<=tick<n['end_tick']),key=lambda n:n['id'])
        rows.append({'chart_id':chart['id'],'tick':tick,'chart_end_tick':chart['end_tick'],
            'held_sounding_notes':[{k:n[k] for k in ('id','start_tick','end_tick','string','fret','pitch_midi')} for n in active],
            'complete_shape_at_attack':deepcopy(chart['frets'])})
    return {'policy':deepcopy(POLICY),'releases':rows}

def validate(guitar):
    version=guitar.get('configuration',{}).get('complete_grip_motion_version',0)
    if not version:return {'valid':'complete_grip_motion' not in guitar,'legacy_rule_preserved':True}
    if version!=1 or type(version) is not int:return {'valid':False,'errors':['unknown_complete_grip_motion_version']}
    same=guitar.get('complete_grip_motion')==derive(guitar)
    return {'valid':same,'errors':[] if same else ['complete_grip_motion_does_not_rebuild_from_real_notes']}
