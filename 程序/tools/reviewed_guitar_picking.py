"""按听审页实际播放的录音、指型和拨弦落实逐处选择。"""
from copy import deepcopy
import hashlib
import json

from accompaniment_arrange import TUNING
from guitar_complete_grip_motion import PROTECTED, derive, locked_note_ids
from guitar_grip_policy import grip_position_path
from listening_reviews import for_recording


def review_binding(review):
    """Fingerprint the recording-bound decision after checking its original chord and plucks."""
    return hashlib.sha256(json.dumps(review, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _matches(guitar, review, original_binding=None):
    a, b = review['start_tick'], review['end_tick']
    if original_binding != review_binding(review):
        chord = next((c for c in guitar['readable_harmony'] if c['id'] == review['chord_id']), None)
        if (not chord or chord['name'] != review['sounding_chord']
                or (chord['start_tick'], chord['end_tick']) != (a, b)
                or any(abs(chord[k]-review[k]) > .015 for k in ('start_seconds','end_seconds'))):
            return False
    fields = ('start_tick','end_tick','string','fret','pitch_midi','velocity')
    played = sorted([n[k] for k in fields] for n in guitar['notes']
                    if n['start_tick'] < b and n['end_tick'] > a and n.get('reviewed_pluck_id') != review['key'])
    return played == review['base_plucks']


def apply_reviews(project, audit):
    guitar = project['arrangements']['guitar']
    reviews = for_recording(project.get('shared_analysis',{}).get('input_binding',{})).get('picking_reviews', [])
    existing = {r['key'] for r in verified_reviews(project)} if guitar.get('applied_picking_reviews') else set()
    accepted = []
    for r in reviews:
        if r['key'] in existing:
            accepted.append(r['key'])
            continue
        if not _matches(guitar, r):
            continue
        if r['choice'] == 'B':
            spec = r['extra']
            tick, end = spec['start_tick'], spec['end_tick']
            active = [n for n in guitar['notes'] if n['start_tick'] < end and n['end_tick'] > tick]
            chart = next((d for d in guitar['fingering_diagrams'] if d['start_tick'] <= tick < end <= d['end_tick']), None)
            string, fret = spec['string'],spec['fret']
            if (len(active) != 1 or not chart or chart['frets'].get(str(string)) != fret
                    or spec['pitch_midi'] != TUNING[string]+chart['capo']+fret):
                continue
            primary, = active
            if (not primary.get('stable_vocal_pattern_id') or primary['string'] == string
                    or primary['id'] in locked_note_ids(guitar)
                    or any(primary.get(k) for k in (*PROTECTED,'manual_locked','user_locked','locked_fields'))
                    or (primary['start_tick'],primary['end_tick']) != (tick,end)):
                continue
            event = next((e for e in guitar['attack_events'] if e['start_tick']==tick and e['note_ids']==[primary['id']]), None)
            if event is None:
                continue
            extra = {**primary, **spec, 'id': primary['id']+'_reviewed', 'role':'harmony', 'velocity':68,
                     'right_hand_token':str(string), 'finger':chart['fingers'].get(str(string),0),
                     'section_paired_pluck':True,'reviewed_pluck_id':r['key']}
            notes = sorted([*guitar['notes'],extra], key=lambda n:(n['start_tick'],n['string'],n['id']))
            path = grip_position_path({**guitar,'notes':notes}, project['accepted_vocal_project'])
            if not path['valid']:
                continue
            guitar['notes'] = notes
            event['note_ids'].append(extra['id'])
            event['kind'] = 'pinch'
            guitar['hand_positions'] = path['positions']
            guitar['grip_hand_positions'] = deepcopy(path['positions'])
            guitar['grip_position_rate'] = path.get('max_frets_per_second',0.)
            guitar['complete_grip_motion'] = derive(guitar)
            audit['new_vocal_notes'] += 1
            audit['hand_path'] = {k:v for k,v in path.items() if k != 'positions'}
            for change in reversed(guitar.get('adjustments', [])):
                if change['type']=='section_stable_vocal_patterns':
                    change['new_vocal_notes']=audit['new_vocal_notes']
                    break
        elif r['choice'] not in ('A','same','either'):
            continue
        accepted.append(r['key'])
    if accepted:
        guitar['applied_picking_reviews'] = accepted


def verified_reviews(project):
    guitar = project['arrangements']['guitar']
    keys = guitar.get('applied_picking_reviews', [])
    added = [n for n in guitar['notes'] if n.get('reviewed_pluck_id')]
    if project.get('right_hand_selection'):
        # A user edit can replace half a reviewed chord. Notes outside that range are preserved.
        added = [n for n in added if n['reviewed_pluck_id'] in keys]
    if not keys and not added:
        return []
    table = for_recording(project['shared_analysis']['input_binding']).get('picking_reviews', [])
    records = [r for r in table if r['key'] in keys]
    bindings = project.get('harmony_v2', {}).get('picking_review_bindings', {})
    if [r['key'] for r in records] != keys or any(
            not _matches(guitar, r, bindings.get(r['key'])) for r in records):
        raise ValueError('听审记录与当前录音、和弦或当时实际听到的弹法不符。')
    expected = [(r['key'],r['extra']) for r in records if r['choice']=='B']
    by_key = {n['reviewed_pluck_id']:n for n in added}
    if len(added)!=len(expected) or set(by_key)!={key for key,_ in expected}:
        raise ValueError('听审要求补拨的音与现谱数量不符。')
    for key,spec in expected:
        n = by_key[key]
        if (any(n[k]!=v for k,v in spec.items()) or n['velocity']!=68 or n['role']!='harmony'
                or not n.get('section_paired_pluck') or n['right_hand_token']!=str(spec['string'])):
            raise ValueError('听审补拨的弦号、品位、力度或时值与试听不同。')
    return records
