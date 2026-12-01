"""把同一段原伴奏中多拆出来的短和弦合并，供印谱和吉他实弹共用。"""
from copy import deepcopy

from accompaniment_analysis import CHORD_TYPES, chord_name
from accompaniment_arrange import TUNING
from guitar_capo import capo_at
from guitar_full_grips import song_grip
from guitar_readable_arrangement import guitar_shared_view
from listening_reviews import for_recording
from score_export import PPQ


def same_plucks(chord, alternative, notes, capo):
    """用另一种常用指型拨原来的弦，每个音连八度都必须相同。"""
    played = [n for n in notes if chord['start_tick'] <= n['start_tick'] < chord['end_tick']]
    if (not played or min(n['start_tick'] for n in played) != chord['start_tick']
            or max(n['end_tick'] for n in played) != chord['end_tick']
            or len({n['pitch_midi'] for n in played}) < 2):
        return False
    grips = [dict(song_grip(c['root_pc'], c['quality'], c['bass_pc'], capo)) for c in (chord, alternative)]
    return all(all(grip.get(n['string']) == n['fret'] for grip in grips)
               and TUNING[n['string']]+capo+n['fret'] == n['pitch_midi'] for n in played)


def held_chord(rows, chosen, root, quality, bass):
    left, right = rows[0], rows[-1]
    return {**deepcopy(chosen), 'id': left['id'], 'start_tick': left['start_tick'],
             'end_tick': right['end_tick'], 'start_seconds': left['start_seconds'],
             'end_seconds': right['end_seconds'], 'root_pc': root, 'bass_pc': bass, 'quality': quality,
             'identity': [root, quality, bass], 'bass_is_inversion': bass != root,
             'functional_root': (root-left['key']['tonic_pc']) % 12,
             'pitch_classes': [(root+i) % 12 for i in CHORD_TYPES[quality]],
             'name': chord_name(root, quality, bass, left['key']),
             'source_harmony_ids': list(dict.fromkeys(i for h in rows for i in h.get('source_harmony_ids', [])))}


def one_chord(left, right, source, notes=(), capo=0, beat=PPQ):
    if (left['end_tick'] != right['start_tick'] or left['key'] != right['key']
            or left['bass_pc'] != right['bass_pc']):
        return None
    # 两个原声窗口各有判断时，只合并确实能原弦原音弹完的短段，优先保留长和弦。
    options = sorted(((left,right),(right,left)), key=lambda pair: (
        pair[0]['end_tick']-pair[0]['start_tick'], pair[0]['quality'] in ('','m')), reverse=True)
    for chosen, other in options:
        root, quality, bass = chosen['root_pc'], chosen['quality'], chosen['bass_pc']
        if other['end_tick']-other['start_tick'] > beat:
            continue
        if source and (source['root_pc'] != root or source['bass_pc'] != bass):
            continue
        ordinary = (source and quality in ('', 'm') and set(chosen['pitch_classes']) <= set(source['pitch_classes'])
                    and (set(chosen['pitch_classes']) <= set(other['pitch_classes']) or
                         (root == other['root_pc'] and other['quality'] in ('sus2', 'sus4'))))
        if ordinary or same_plucks(other, chosen, notes, capo):
            return held_chord([left,right], chosen, root, quality, bass)
    return None


def prepare_song_chords(project):
    from guitar_section_patterns import section_blocks, _editable_bars, measure_timeline
    guitar = project['arrangements']['guitar']
    config = guitar['configuration']
    if config.get('song_grips_version') == 1:
        return
    if config.get('common_grip_preference_version') != 2:
        from guitar_pop_chords import select_progression
        guitar['readable_harmony'] = select_progression(project, guitar_shared_view(project)['harmony'])
        return
    shared = project['shared_analysis']
    original = guitar_shared_view(project)['harmony']
    selected, _ = _editable_bars(project, section_blocks(project))
    bars = [bar for bar in measure_timeline(project['accepted_vocal_project']) if bar['number'] in selected]
    raw = {h['id']: h for h in shared['harmony']}
    reviews = for_recording(shared.get('input_binding', {})).get('guitar_chords', [])
    changes = []
    reviewed_ids = set()
    for review in reviews:
        # 用录音时间核对两端，同一范围原先写成一个或几个和弦都能采用。
        first = next((i for i,h in enumerate(original) if abs(h['start_seconds']-review['start_seconds']) < .06), None)
        last = next((i for i,h in enumerate(original) if abs(h['end_seconds']-review['end_seconds']) < .06), None)
        if first is None or last is None or first > last:
            continue
        span = original[first:last+1]
        a,b = span[0]['start_tick'], span[-1]['end_tick']
        if (not any(bar['start_tick'] <= a < b <= bar['end_tick'] for bar in bars)
                or any(l['end_tick'] != r['start_tick'] or l['key'] != r['key'] for l,r in zip(span,span[1:]))
                or capo_at(guitar,a) != capo_at(guitar,b-1)):
            continue
        merged = held_chord(span, span[0], *review['sounding_chord'])
        original = original[:first] + [merged] + original[last+1:]
        reviewed_ids.add(merged['id'])
        changes.append(dict(start_tick=a,end_tick=b,before=[h['name'] for h in span],after=merged['name'],basis='player_requested'))
    harmony = []
    for right in original:
        left = harmony[-1] if harmony else None
        if (left and left['id'] not in reviewed_ids and right['id'] not in reviewed_ids
                and left['name'] != 'N.C.' and right['name'] != 'N.C.'):
            bar = next((b for b in bars if b['start_tick'] <= left['start_tick']
                        and right['end_tick'] <= b['end_tick']), None)
            beat = 4*PPQ//bar['meter'][1] if bar else 0
            if (beat and (left['start_tick']-bar['start_tick'])//(2*beat)
                    == (right['end_tick']-1-bar['start_tick'])//(2*beat)):
                ids = left.get('source_harmony_ids', [])
                source = raw.get(ids[0]) if len(ids) == 1 and ids == right.get('source_harmony_ids') else None
                capo = capo_at(guitar, left['start_tick'])
                merged = (one_chord(left, right, source, guitar['notes'], capo, beat)
                          if left['name'] != right['name'] and capo == capo_at(guitar, right['end_tick']-1) else None)
                if merged:
                    changes.append({'start_tick': left['start_tick'], 'end_tick': right['end_tick'],
                                    'before': [left['name'], right['name']], 'after': merged['name'],
                                    'basis': 'one_recorded_chord' if source else 'same_strings_and_pitches'})
                    harmony[-1] = merged
                    continue
        harmony.append(right)
    config['song_grips_version'] = 1
    from guitar_pop_chords import select_progression
    guitar['readable_harmony'] = select_progression(project, harmony)
    guitar['song_chord_changes'] = sorted(changes,key=lambda row:row['start_tick'])
