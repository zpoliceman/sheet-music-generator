"""伴奏版本和吉他、钢琴共用的器乐起音资格。"""
KEY = 'accompaniment_policy_version'
VERSION = '3.3'


def enabled(binding):
    if KEY not in binding:
        return False
    if binding[KEY] != VERSION:
        raise ValueError('未知伴奏策略')
    return True


def active(ir, pure, gate, sid, t):
    section = next((s for s in ir['sections'] if s['section_id'] == sid
                    and s['start_tick'] <= t < s['end_tick']), None)
    if not section or section.get('section_status') != 'analyzed_active':
        return False
    if any(s['section_id'] == sid for s in pure):
        return False
    for key in ('rest_intervals', 'ringout_intervals', 'lead_opened_intervals'):
        if any(r['start_tick'] <= t < r['end_tick'] for r in gate.get(key, ())):
            return False
    return any(r.get('section_id', sid) == sid and r['start_tick'] <= t < r['end_tick']
               for r in gate.get('texture_onset_intervals', gate.get('allowed_onset_intervals', ())))


def locked(guitar, note):
    return (any(note.get(k) for k in ('locked', '_locked', 'manual_locked', 'user_locked',
                                      'lock_fingering', 'locked_fields', 'reviewed_pluck_id', 'selection_action_id'))
            or any(note.get('id') in guitar.get(k, ()) for k in ('locked_note_ids', 'manual_locked_note_ids')))


def freeze(guitar):
    return dict(positions=guitar['hand_positions'],
                leads={n['id']: n for n in guitar['notes'] if n.get('role') == 'instrumental_melody'},
                techniques=guitar.get('instrumental_techniques', []))
