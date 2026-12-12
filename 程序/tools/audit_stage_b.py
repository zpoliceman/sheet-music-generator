"""Compare two private preparations of the official print input for each library song."""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
import types

from platform_runtime import PROGRAM
from regression_songs import SONGS

PREVIEW = PROGRAM / 'HTML/runtime/stageB_benchmark_preview'
AUDIT = PREVIEW / 'audit'
sys.path.insert(0, str(PROGRAM / 'HTML/scripts'))


def read(path):
    return json.loads(path.read_bytes())


def prepare(args):
    """Use the production selector in both runs, with Stage B disabled for the control."""
    from prepare_print_source import main as prepare_print

    source, phase = args
    song = source.parents[2].name
    directory = AUDIT / 'cache' / phase / song
    directory.parent.mkdir(parents=True, exist_ok=True)
    # Use a new directory for the real preparation so an interrupted job is never reused.
    with tempfile.TemporaryDirectory(dir=directory.parent) as scratch, ExitStack() as stack:
        destination = Path(scratch) / 'prepared'
        stack.enter_context(patch.object(sys, 'argv', ['prepare', '--source', str(source.parent),
                                                       '--output', str(destination)]))
        if phase == 'before':
            bypass = types.ModuleType('instrumental_rhythm_v2')
            bypass.stabilize_instrumental_rhythm_v2 = lambda project: {}
            original = sys.modules.get(bypass.__name__)
            sys.modules[bypass.__name__] = bypass
            def restore():
                if original is None:
                    sys.modules.pop(bypass.__name__, None)
                else:
                    sys.modules[bypass.__name__] = original
            stack.callback(restore)
        with redirect_stdout(io.StringIO()):
            prepare_print()
        directory.mkdir(exist_ok=True)
        for name, target in [('project.json', 'project.json'), ('guitar/repeat_plan.json', 'plan.json')]:
            (destination / name).replace(directory / target)
    print(phase, song, flush=True)


INSTRUMENTAL = {'intro', 'interlude', 'outro', 'instrumental'}


def melody(note):
    return bool(note['role'] == 'instrumental_melody' or note.get('source_melody_id') or note.get('melody_accent'))


def route_metrics(project, plan):
    """Count played visits, charging separately written variation bars once (Stage A convention)."""
    bars = plan['actual_measure_timeline']
    variants = {(v['canonical_measure'], v['source_measure'])
                for grp in plan.get('repeat_groups', ()) for v in grp.get('variant_bars', ())}
    if plan.get('blocks'):
        groups = [([o['first']-1 for o in b['occurrences']], b['length_bars']) for b in plan['blocks']]
    else:
        groups = [(b['starts'], b['length']) for b in project['guitar_performance_edition']['blocks']]
    played = sorted(i for starts, length in groups for s in starts for i in range(s, s+length))
    assert played == list(range(len(bars)))
    from audit_stage_a import signature
    harmony = [signature(b) for b in project['harmony_v2']['measures']]
    for starts, length in groups:
        for s in starts[1:]:
            for j in range(length):
                a, b = starts[0] + j, s + j
                if (a + 1, b + 1) not in variants:
                    assert bars[a]['meter'] == bars[b]['meter'] and harmony[a] == harmony[b]
    covered = len(bars) - sum(length for _, length in groups)
    net = covered - len(variants)
    assert plan.get('saved_bars', net) == net
    return covered, net


def six_strings(frets):
    return tuple(frets.get(s, frets.get(str(s), -1)) for s in range(6, 0, -1))


def printed_grips(project):
    from approved_guitar_grips import approved, chord_key
    from guitar_print_guides import chart_library
    library = approved()
    assert sum(map(len, library.values())) == 132
    events = {e['chord_id']: e for m in project['harmony_v2']['measures'] for e in m['events']}
    invalid = []
    for event in events.values():
        row = library.get(chord_key(event['shape_name']), {}).get(six_strings(event['frets']))
        if not row or row['id'] != event['grip_id']:
            invalid.append(event['chord_id'])
    guides = chart_library(project)
    for span in guides['spans']:
        grip = guides['grips'][span['shape']]
        expected = events[span['chord']]
        if (six_strings(grip['frets']) != six_strings(expected['frets'])
                or chord_key(grip['name']) != chord_key(expected['shape_name'])):
            invalid.append(span['start'])
    return dict(chords=len(events), guides=len(guides['spans']), invalid=invalid)


def inspect(project, plan, profiles):
    from accompaniment_arrange import TUNING, grip_info
    from guitar_capo import capo_at, fret_at
    from guitar_pattern_performance import rhythm_events
    from guitar_rhythm_beams import verified_attack_durations
    from harmony_v2_playability import protected_indices
    from reviewed_guitar_picking import verified_reviews
    bars = plan['actual_measure_timeline']
    starts = [b['start_tick'] for b in bars]
    def bar_index(tick):
        index = bisect_right(starts, tick) - 1
        return index if index >= 0 and tick < bars[index]['end_tick'] else None
    def owner(tick):
        return next((s for s in profiles if s['start_tick'] <= tick < s['end_tick']), None)
    guitar = project['arrangements']['guitar']
    protected = protected_indices(project)
    ids = {n['id'] for n in guitar['notes']}
    assert len(ids) == len(guitar['notes'])
    onsets = defaultdict(list)
    counts = Counter()
    drift_histogram = Counter()
    errors = []
    for i, note in enumerate(guitar['notes']):
        t = note['start_tick']
        onsets[t].append(note)
        index = bar_index(t)
        if index is None:
            counts['outside_timeline'] += 1
            continue
        b = bars[index]
        rel = t - b['start_tick']
        section = owner(t)
        if section and rel % 240:
            if melody(note):
                counts['melody_off8'] += 1
            else:
                counts['bed_off8'] += 1
                if section['base_step'] >= 240 and i not in protected:
                    counts['strict_bed_off8'] += 1
                if section['base_step'] == 120:
                    counts['groove_bed_off8'] += 1
        if rel % 120:
            counts['guitar_drift'] += 1
            counts['instrumental_drift' if section else 'vocal_bed_drift'] += 1
            drift_histogram[rel] += 1
        if note['end_tick'] - t < 120:
            counts['short_notes'] += 1
        if TUNING[note['string']] + capo_at(guitar, t) + note['fret'] != note['pitch_midi']:
            errors.append(dict(tick=t, error='pitch', notes=[note['id']]))
    held = []
    maximum = guitar['configuration'].get('maximum_fret', 12)
    boundaries = {c['start_tick'] for c in guitar['configuration'].get('capo_segments', ())}
    for tick in sorted(set(onsets) | boundaries):
        held = [n for n in held if n['end_tick'] > tick] + onsets.get(tick, [])
        hand = {n['string']: fret_at(n, guitar, tick) for n in held}
        for name, test in [('string_overlap', len(hand) != len(held)), ('unplayable_grip', grip_info(hand) is None),
                           ('invalid_fret', any(not 0 <= f <= maximum for f in hand.values()))]:
            if test:
                errors.append(dict(tick=tick, error=name, notes=[n['id'] for n in held]))
    explicit = verified_attack_durations(guitar)
    stage_b_ticks = set()
    for event in guitar.get('attack_events', []):
        if event.get('right_hand_duration_source') == 'instrumental_rhythm_v2':
            tick = event['start_tick']
            assert tick not in stage_b_ticks
            stage_b_ticks.add(tick)
            assert tick in explicit and event['note_ids'] == sorted(n['id'] for n in onsets[tick])
            for n in onsets[tick]:
                assert n.get('right_hand_duration_source') == 'instrumental_rhythm_v2'
                assert n.get('right_hand_duration_ticks') == explicit[tick]
    reviews = verified_reviews(project)
    if project.get('instrumental_rhythm_v2'):
        for t, notes in onsets.items():
            i = bar_index(t)
            if i is None or not owner(t):
                continue
            b = bars[i]
            if any(b['start_tick'] < r['end_tick'] and r['start_tick'] < b['end_tick'] for r in reviews):
                continue
            if any(n.get('selection_action_id') for n in notes):
                continue
            assert t in stage_b_ticks, ('missing explicit instrumental attack duration', t)
    attacks = [defaultdict(list) for _ in bars]
    for tick, group in onsets.items():
        index = bar_index(tick)
        if index is not None:
            attacks[index][tick] = group
    for bar, group in zip(bars, attacks):
        stems = rhythm_events(guitar, bar['start_tick'], bar['end_tick'], group,
                              bar['meter'], bar.get('pickup'), explicit)
        for i, (tick, length) in enumerate(stems):
            if not owner(tick):
                continue
            if tick in group and min(n['end_tick'] - tick for n in group[tick]) == 360:
                counts['ringing_360'] += 1
            if length == 360:
                counts['dotted8'] += 1
                if i+1 >= len(stems) or stems[i+1][0] - tick != 360:
                    counts['dotted8_without_next_360'] += 1
    for n in project['accepted_vocal_project']['quantized_notes']:
        t = n['start_tick']
        # Grace notes may be represented at the last bar line.
        i = bisect_right(starts, t) - 1
        if i >= 0 and (t - starts[i]) % 120:
            counts['frozen_voice_drift'] += 1
            counts['frozen_voice_rebar_drift'] += int(bool(bars[i].get('listening_rebarred')))
    counts['covered'], counts['net_saved'] = route_metrics(project, plan)
    return dict(metrics=dict(counts), drift_by_bar_offset=dict(drift_histogram),
                playability=errors, grips=printed_grips(project), reviews=len(reviews))


def compare_locks(before, after, old_plan, plan):
    from harmony_v2_playability import protected_indices
    from reviewed_guitar_picking import verified_reviews
    left = before['arrangements']['guitar']
    right = after['arrangements']['guitar']
    assert old_plan['actual_measure_timeline'] == plan['actual_measure_timeline']
    assert before['accepted_vocal_project'] == after['accepted_vocal_project']
    assert before.get('right_hand_selection') == after.get('right_hand_selection')
    for name in ('readable_harmony', 'fingering_diagrams', 'configuration', 'applied_picking_reviews',
                 'selected_pattern_actions'):
        assert left.get(name) == right.get(name), name
    for name, value in before['harmony_v2'].items():
        if name != 'source_digest':
            assert after['harmony_v2'][name] == value, name
    assert verified_reviews(before) == verified_reviews(after)
    new = {n['id']: n for n in right['notes']}
    prior = left['notes']
    protected = protected_indices(before)
    bars = plan['actual_measure_timeline']
    starts = [b['start_tick'] for b in bars]
    sections = [s for s in before['shared_analysis']['sections'] if s['kind'] in INSTRUMENTAL]
    def untouched(tick):
        i = bisect_right(starts, tick) - 1
        if i < 0 or tick >= bars[i]['end_tick']:
            return True
        b = bars[i]
        return not b.get('listening_rebarred') and not any(
            s['start_tick'] < b['end_tick'] and b['start_tick'] < s['end_tick'] for s in sections)
    for name in ('notes', 'attack_events'):
        assert [n for n in left.get(name, ()) if untouched(n['start_tick'])] == [
            n for n in right.get(name, ()) if untouched(n['start_tick'])], ('unchanged vocal bars', name)
    events = [(m['start_tick'] + e['at'], m['start_tick'] + e['end_at'], e)
              for m in after['harmony_v2']['measures'] for e in m['events']]
    chord_ticks = [a for a, _, _ in events]
    for i, old in enumerate(prior):
        n = new.get(old['id'])
        if i in protected or not n or all(n[k] == old[k] for k in ('start_tick', 'string', 'fret')):
            continue
        tick = n['start_tick']
        j = bisect_right(chord_ticks, tick) - 1
        assert j >= 0 and tick < events[j][1], ('changed accompaniment in N.C.', n)
        assert n['fret'] == events[j][2]['frets'].get(str(n['string'])), ('changed accompaniment fret', n)
    melody_groups = defaultdict(set)
    for note in (n for n in prior if melody(n)):
        n = new[note['id']]
        assert all(n.get(k) == note.get(k) for k in ('pitch_midi','source_melody_id','role')), note['id']
        melody_groups[note['start_tick']].add(n['start_tick'])
    last_tick = None
    for at in sorted(melody_groups):
        ticks = melody_groups[at]
        assert len(ticks) == 1 and (last_tick is None or min(ticks) > last_tick), (at, ticks, 'melody order')
        last_tick = max(ticks)
    assert {n['id'] for n in prior if melody(n)} == {n['id'] for n in new.values() if melody(n)}
    reviewed = verified_reviews(before)
    for i in protected:
        n = prior[i]
        if (n.get('reviewed_pluck_id') or n.get('selection_action_id') or
            any(r['start_tick'] < n['end_tick'] and n['start_tick'] < r['end_tick'] for r in reviewed)):
            assert n == new[n['id']], n['id']
        else:
            keys = ['pitch_midi', 'string', 'fret']
            if not melody(n):
                keys += ['start_tick', 'end_tick']
            assert all(n.get(k) == new[n['id']].get(k) for k in keys), n['id']
    return dict(protected_notes=len(protected), melody_notes=sum(map(melody, prior)), reviews=len(reviewed))


def compare(source):
    from instrumental_rhythm_v2 import stabilize_instrumental_rhythm_v2
    song = source.parents[2].name
    before, after = [read(AUDIT / 'cache' / phase / song / 'project.json') for phase in ('before', 'after')]
    old_plan, plan = [read(AUDIT / 'cache' / phase / song / 'plan.json') for phase in ('before', 'after')]
    profiles = after['instrumental_rhythm_v2']['sections']
    locks = compare_locks(before, after, old_plan, plan)
    serial = json.dumps(after, sort_keys=True)
    stabilize_instrumental_rhythm_v2(after)
    assert json.dumps(after, sort_keys=True) == serial, 'second call changed the prepared score'
    return dict(song=song, before=inspect(before, old_plan, profiles), after=inspect(after, plan, profiles),
                locks=locks, sections=profiles, benchmark=benchmark_offsets(song, before, after, plan))


def benchmark_offsets(song, before, after, plan):
    """Read the investigation's requested paper examples; used only by this audit."""
    from beat_phase_alignment import display_measure
    examples = {SONGS.get('folded_verse'): [(6, 'bass'), (38, 'bass')],
                SONGS.get('eb_chorus'): [(9, 'instrumental_melody'), (84, 'all')]}
    result = []
    for visit, role in examples.get(song, ()):
        bar = plan['actual_measure_timeline'][visit - 1]
        a, z = bar['start_tick'], bar['end_tick']
        offsets = [sorted({n['start_tick'] - a for n in p['arrangements']['guitar']['notes']
                           if a <= n['start_tick'] < z and (role == 'all' or n['role'] == role)})
                   for p in (before, after)]
        paper = display_measure(before['accepted_vocal_project'], bar['number'])
        result.append(dict(visit=visit, paper=paper, start_tick=a, role=role, before=offsets[0], after=offsets[1]))
    return result


def write_report(sources):
    rows = [compare(source) for source in sources]
    (AUDIT / 'songs.json').write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding='utf-8')
    lines = ['# Stage B 全库节奏复核', '',
             '每首曲目都从正式打印准备入口读取两次。第一遍跳过 Stage B，第二遍启用 Stage B。按最终小节起点计算吉他起音的拍位。节奏列按演奏次序计数，反复覆盖和净省列按正式打印路线计数。每格依次写 Stage A 和 Stage B 的结果。', '',
             '| 曲目 | 八分基本脉冲段内可整理的偏格伴奏音 | 全部器乐段偏八分格的伴奏音 | 器乐旋律偏八分格 | 全曲吉他偏十六分格 | 器乐附点八分符干 | 反复覆盖小节 | 净省小节 | 按弦问题 | 六弦指型匹配率 |',
             '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    keys = ['strict_bed_off8','bed_off8','melody_off8','guitar_drift','dotted8','covered','net_saved','playability']
    totals = [Counter(), Counter()]
    def pair(a, b):
        return ' → '.join(map(str, (a, b)))
    for row in rows:
        values = []
        for i, phase in enumerate(('before','after')):
            x = Counter(row[phase]['metrics'])
            x['playability'] = len(row[phase]['playability'])
            totals[i].update(x)
            values.append(x)
        rates = []
        for phase in ('before', 'after'):
            g = row[phase]['grips']
            rates.append(f"{1-len(g['invalid'])/(g['chords']+g['guides']):.2%}")
        lines.append('| ' + ' | '.join([row['song']] + [pair(values[0][k],values[1][k]) for k in keys]
                                       + [pair(*rates)]) + ' |')
    def rate(phase):
        guides = [r[phase]['grips'] for r in rows]
        return f"{1 - sum(len(g['invalid']) for g in guides)/sum(g['chords']+g['guides'] for g in guides):.2%}"
    lines.append('| **合计** | ' + ' | '.join([pair(totals[0][k],totals[1][k]) for k in keys] +
                                          [pair(rate('before'),rate('after'))]) + ' |')
    lines.extend(['', '八分基本脉冲列只统计可移动的非旋律吉他音，另列的全部器乐段计数也包含真实十六分音型及锁定音。附点八分符干按正式绘图采用的右手时值计算，同刻多根琴弦拨响只算一个符干。', '',
                  f'按所在段落拆分，器乐段吉他偏十六分格 {pair(totals[0]["instrumental_drift"], totals[1]["instrumental_drift"])}，唱段吉他偏十六分格 {pair(totals[0]["vocal_bed_drift"], totals[1]["vocal_bed_drift"])}。锁定的人声音符中，全曲共有 {pair(totals[0]["frozen_voice_drift"], totals[1]["frozen_voice_drift"])} 个偏十六分格，其中位于听审重划小节的有 {pair(totals[0]["frozen_voice_rebar_drift"], totals[1]["frozen_voice_rebar_drift"])} 个。', ''])
    chords = sum(r['after']['grips']['chords'] for r in rows)
    guides = sum(r['after']['grips']['guides'] for r in rows)
    invalid = sum(len(r['after']['grips']['invalid']) for r in rows)
    lines += [f"两版器乐段分别有 {totals[0]['ringing_360']} 和 {totals[1]['ringing_360']} 次拨弦的最短弦音实际响了 360 tick。Stage B 的 {totals[1]['dotted8']} 个附点八分符干中，{totals[1]['dotted8']-totals[1]['dotted8_without_next_360']} 个在同小节 360 tick 后接下一次拨弦。", '']
    lines.append(f'逐一核对 {chords} 个和弦时段的指型编号及六根弦的品位，并检查 {guides} 个印图时段与对应和弦完全一致。两项合计匹配率 {(1-invalid/(chords+guides)):.2%}。按弦问题逐个起音及变调夹切换位置检查同时发声的琴弦、实际音高、相对品位及手指跨度。')
    lines += ['', f"全库逐音比对了 {sum(r['locks']['melody_notes'] for r in rows)} 个器乐旋律音的编号、音高及起音顺序，核对了 {sum(r['locks']['reviews'] for r in rows)} 处右手听审记录。两版的人声工程、拍号、小节线、和声事件、指法图和变调夹配置逐项相同。每首临时工程第二次运行整理函数，工程内容均保持一致。"]
    examples = [(r['song'], b) for r in rows for b in r['benchmark']]
    if examples:
        lines += ['', '## 双基准的实际拍位', '',
                  '演奏序号把弱起算作第一节，纸面编号沿用 PDF。下表从正式准备工程逐音读出小节内的起音位置，单位为 tick，240 tick 是一个八分音符。', '',
                  '| 曲目 | 演奏序号 | 纸面编号 | 检查声部 | Stage A 起音 | Stage B 起音 |',
                  '|---|---:|---:|---|---|---|']
        names = {'bass':'低音','instrumental_melody':'器乐旋律','all':'全部吉他拨弦'}
        for song, b in examples:
            old = '、'.join(map(str,b['before']))
            new = '、'.join(map(str,b['after']))
            lines.append(f"| {song} | {b['visit']} | {b['paper']} | {names[b['role']]} | {old} | {new} |")
        from urllib.parse import quote
        for song in dict.fromkeys(song for song, _ in examples):
            lines.append(f'- [{song}.pdf]({quote(song)}.pdf)')
    (PREVIEW / '23首审计.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print(dict(totals[0]), dict(totals[1]), flush=True)
    assert all(not r['after']['playability'] and not r['after']['grips']['invalid'] and
               all(r['after']['metrics'].get(k, 0) == 0 for k in ('strict_bed_off8', 'guitar_drift',
                   'short_notes', 'dotted8_without_next_360')) and
               all(r['before']['metrics'][k] == r['after']['metrics'][k] for k in ('net_saved','covered'))
               for r in rows), '核验发现偏差，详情见 songs.json'


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('phase', choices=('before', 'after', 'report'))
    cli.add_argument('--workers', type=int, default=3)
    cli.add_argument('songs', nargs='*')
    args = cli.parse_args()
    sources = sorted((PROGRAM.parent / '可编辑工程').glob('*/*/score/project.json'))
    if args.songs:
        sources = [p for p in sources if p.parents[2].name in args.songs]
    if args.phase == 'report':
        write_report(sources)
    else:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            list(pool.map(prepare, [(source, args.phase) for source in sources]))


if __name__ == '__main__':
    main()
