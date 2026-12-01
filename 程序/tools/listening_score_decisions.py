"""Apply recording-bound vocal decisions to the score used by both PDF renderers."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[1] / 'config/listening_score_decisions.json'


def _join(left, right):
    if (left['start_tick'] + left['duration_ticks'] != right['start_tick']
            or left.get('pitch_midi') is None or left['pitch_midi'] != right['pitch_midi']):
        raise ValueError('连唱的两段必须时间相连且同音高')
    if left.get('piece_id') != right.get('piece_id'):
        right['tie_from_event_id'] = left['id']
    for event, direction in ((left, 'start'), (right, 'stop')):
        if direction not in event['ties']:
            event['ties'] = [x for x in ('stop','start') if x == direction or x in event['ties']]


def apply_decisions(project, table=None):
    from accompaniment_analysis import SongClock
    from guitar_song_form import source_digest
    from score_export import attach_lyrics, split_interval

    vocal = project['accepted_vocal_project']
    if table is None:
        table = (json.loads(CONFIG.read_bytes()) if CONFIG.is_file() else {})
    rule = table.get(vocal['inputs']['mix_audio_sha256'])
    if not rule or not rule['edits']:
        return False
    digest = hashlib.sha256(json.dumps(rule, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if vocal.get('listening_score_decisions') == digest:
        return False
    # An independent new transcription can have different note IDs. The old edition
    # applies only to the source notes against which the decisions were verified.
    if vocal['inputs']['notes_sha256'] != rule['notes_sha256']:
        return False
    form = project.get('guitar_performance_edition')
    bound = form and form.get('source') == source_digest(project)
    notes = {n['id']:n for n in vocal['quantized_notes']}
    events = vocal['events']
    chars = {c['index']:c for c in vocal['lyrics']['characters']}
    owners = set()
    clock = SongClock(vocal)
    for op in rule['edits']:
        ids = op['pieces']
        pieces = [notes[k] for k in ids]
        spans = [[e for e in events if e.get('piece_id') == k] for k in ids]
        if (not all(spans) or [n['pitch_midi'] for n in pieces] != op['pitches']
                or [n.get('lyric_index') for n in pieces] != op['owners']):
            raise ValueError('听审绑定的谱音或字已改变，不能沿用旧位置')
        if op['kind'] == 'recognized_pitch':
            if not all(e['pitch_midi'] == op['pitches'][0] for e in spans[0]):
                raise ValueError('谱面音与确认音不一致')
            pieces[0]['pitch_midi'] = op['target']
            for e in spans[0]:
                e['pitch_midi'] = op['target']
            continue
        if op['kind'] == 'sustained_transition':
            _join(spans[0][-1], spans[1][0])
            continue
        if op['kind'] != 'lyric_boundary' or len(spans[1]) != 1:
            raise ValueError('无法在当前持续音上放置两个字')
        first, second = op['owners']
        previous = first-1
        if ([chars[i]['text'] for i in (previous,first,second)] != op['words']
                or not chars[previous]['line_index'] == chars[first]['line_index'] == chars[second]['line_index']):
            raise ValueError('挂词与原句顺序不符')
        original = spans[1][0]
        start = original['start_tick']
        end = start + original['duration_ticks']
        cut = clock.quantize(chars[second]['start_seconds'],30)
        if not start < cut < end:
            raise ValueError('字头不在核实的持续音内')
        barstart = start-original['offset_ticks']
        timeline = vocal['timing'].get('measure_timeline')
        length = (timeline[original['measure']-1]['end_tick'] - barstart) if timeline else vocal['statistics']['bar_ticks']
        parts=[]
        for a,b,owner in ((start,cut,first),(cut,end,second)):
            for shape in split_interval(a-barstart,b-barstart,length):
                e = deepcopy(original)
                e.update(shape, offset_ticks=shape['start_tick'], start_tick=shape['start_tick']+barstart,
                         lyric_index=owner, ties=[], id=original['id']+'.word'+str(len(parts)))
                parts.append(e)
        for left,right in zip(parts,parts[1:]):
            _join(left,right)
        if 'start' in original['ties']:
            parts[-1]['ties'].append('start')
        if 'stop' in original['ties']:
            parts[0]['ties'].insert(0,'stop')
        i=events.index(original)
        events[i:i+1]=parts
        pieces[0]['lyric_index']=previous
        pieces[1]['lyric_index']=first
        pieces[1]['sung_word_boundaries']=[{'character_index':first,'tick':start},{'character_index':second,'tick':cut}]
        for e in spans[0]:
            e['lyric_index']=previous
        owners.update((previous,first,second))
    if owners:
        group=[e for e in events if e.get('lyric_index') in owners]
        mapping=attach_lyrics(group,[chars[i] for i in sorted(owners)])
        if mapping['unmapped_character_indices'] or mapping['issues']:
            raise ValueError('听审挂词造成丢字或词序错误')
        original=vocal['lyric_mapping']
        original['mapping']=sorted([r for r in original['mapping'] if r['character_index'] not in owners]+mapping['mapping'],
                                   key=lambda r:r['character_index'])
    vocal['listening_score_decisions']=digest
    if bound:
        form['source']=source_digest(project)
    return True
