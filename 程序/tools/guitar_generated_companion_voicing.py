"""新原型的自动和声填充可在绑定和弦内重新配音；来源主线和独立声部不变。"""
from copy import deepcopy
from accompaniment_arrange import TUNING

POLICY={'version':1,'name':'source_first_generated_chord_filling',
    'source_logical_phrase_boundaries_unchanged':True,'only_unclaimed_generated_harmony':True,
    'preserve_all_attacks_and_full_durations':True,'preserve_functional_bass_pitch_class':True,
    'maximum_pitch_change_semitones':12,'maximum_fret':12}
PROTECTED=('locked','_locked','lock_fingering','source_melody_id','source_voice_id',
    'voice_realization_group','voice_source_claim_ids','source_request_id','source_request_ids',
    'source_request_pitch_midi','source_backbone_section_id')

def eligible(note):
    return note.get('role')=='harmony' and not any(note.get(k) for k in PROTECTED)

def bind(shared,guitar):
    from guitar_complete_grip_motion import locked_note_ids
    harmony={h['id']:h for h in shared['harmony']};locks=locked_note_ids(guitar)
    source=[n for n in guitar['notes'] if n.get('source_request_pitch_midi') is not None]
    guitar['configuration']['instrumental_register_voicing_version']=3
    guitar['configuration']['generated_companion_voicing_policy']=deepcopy(POLICY)
    for note in guitar['notes']:
        chord=harmony.get(note.get('chord_id'))
        shared_pitch=any(n['pitch_midi']==note['pitch_midi'] and n['start_tick']<note['end_tick'] and note['start_tick']<n['end_tick'] for n in source)
        if eligible(note) and note['id'] not in locks and chord and not shared_pitch:
            note['generated_companion_chord_pitch_classes']=sorted(set(chord['pitch_classes']))

def alternatives(note,capo,maximum_fret,companion_pitch=None):
    if not eligible(note) or not note.get('generated_companion_chord_pitch_classes') or companion_pitch is not None:return None
    origin=note.get('instrumental_register_source_pitch_midi',note['pitch_midi'])
    classes=set(note['generated_companion_chord_pitch_classes']);choices=[]
    for string in range(6,0,-1):
        for fret in range(min(maximum_fret,12)+1):
            pitch=TUNING[string]+capo+fret
            if pitch%12 in classes and abs(pitch-origin)<=12:
                choices.append((string,fret,pitch,pitch-origin))
    return tuple(sorted(choices,key=lambda x:(x[2]%12!=origin%12,abs(x[3]),x[1],-x[0])))

def realized_change_valid(old,current,capo):
    values=alternatives(old,capo,12)
    if values is None:return False
    shift=current['pitch_midi']-old['pitch_midi']
    return (current['string'],current['fret'],current['pitch_midi'],shift) in values and current.get('instrumental_register_companion_pitch_offset_semitones')==shift
