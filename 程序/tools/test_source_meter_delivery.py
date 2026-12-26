"""Exercise real bar boundaries through arrangement, print serialization and follow clocks."""
import sys
import unittest
import xml.etree.ElementTree as ET
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from accompaniment_analysis import SongClock
from default_guitar_realization import apply_default_right_hand
from export_timing_revision import NS, build_xml, inspect_xml, render_row
from first_generation_source import make_source_clock
from guitar_variable_repeat import measure_timeline
from harmony_v2_guitar import apply
from piano_v2_arrange import arrange_piano_v2
from piano_v2_musicxml import score, readback
from piano_v2_notation import plan
from piano_v2_source import PianoClock, _harmony
from score_export import save_json, sha256
from score_follow_schema import assemble, visit_at
from source_joint_vocal import project_joint_voice
from source_rhythm_joint import decide_joint
from test_harmony_v2_round1 import window
from test_harmony_v2_round3 import fixture
from test_instrumental_rhythm_v2 import note
from test_piano_v2_arrange import fixture as piano_fixture
from test_source_meter_transitions import joint_inputs, pulses


with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]), *sys.path]):
    from HTML.printing.proportional import bind_clock


def arrange(clock, decision):
    bars = clock['measure_timeline']
    project = fixture()
    voice = project['accepted_vocal_project']
    voice['title'] = '试奏'
    voice['notation']['key'].update(fifths=0, tonic='C', label='C', jianpu_one='C')
    voice['notation']['jianpu_reference_midi'] = 60
    first = next(b for b in bars if not b['pickup'])
    # 用一个跨越短小节末线的延音检查分小节记谱，保持引子静默。
    short = next(i for i, b in enumerate(bars) if b['meter'] == [2, 4])
    voice['quantized_notes'] = [dict(id='held', start_seconds=bars[short]['start_seconds'],
                                    end_seconds=bars[short + 1]['end_seconds'], pitch_midi=60,
                                    lyric_index=None, grace=False)]
    with TemporaryDirectory() as folder:
        path = Path(folder) / 'analysis.json'
        save_json(path, dict(configuration={}, pitch_frames=[]))
        voice['inputs'].update(notes_path=str(path), notes_sha256=sha256(path))
        binding = dict(sources=dict(mix=dict(sha256=decision['mix_sha256'])))
        correction = dict(version=4, allow_local_review=True, decision_sha256='synthetic',
                          lyric_onset_version=1, tied_lyric_version=1)
        voice = project_joint_voice(voice, binding, decision, correction)
        voice['first_source_meter_correction'] = correction
    project['accepted_vocal_project'] = voice
    total = bars[-1]['end_tick']
    shared = project['shared_analysis']
    shared.update(timing=voice['timing'], statistics=voice['statistics'],
                  input_binding=dict(vocal_project_sha256='synthetic'),
                  sections=[dict(kind='vocal', label='演唱', start_tick=0, end_tick=total)],
                  harmony_windows=[window(first['start_tick'], total, bass=0)])
    guitar = project['arrangements']['guitar']
    guitar.update(instrument='guitar', notes=[note(b['start_tick'], section='vocal') for b in bars if not b['pickup']])
    harmony = apply(project)
    apply_default_right_hand(project)
    piano_clock = PianoClock(voice)
    piano_clock.actual_measure_timeline = bars
    source = replace(piano_fixture(), accepted_vocal_project=voice, actual_measure_timeline=bars,
                     clock=piano_clock, harmony_v2=_harmony(harmony, bars, total))
    return project, source


def check_downstream(case, clock, decision):
    bars = deepcopy(clock['measure_timeline'])
    project, source = arrange(clock, decision)
    case.assertEqual(measure_timeline(project), bars)
    timing = source.accepted_vocal_project['timing']
    case.assertEqual(timing['score_start_seconds'], 0.)
    case.assertEqual(timing['beat_origin_seconds'], bars[1]['start_seconds'])
    case.assertEqual(source.audio_origin_seconds, 0.)
    case.assertEqual(SongClock(source.accepted_vocal_project).audio_origin_seconds, 0.)
    for b, m in zip(bars, project['harmony_v2']['measures'], strict=True):
        case.assertEqual((m['play_measure'], m['start_tick'], m['end_tick'], m['meter']),
                         (b['number'], b['start_tick'], b['end_tick'], '%s/%s' % tuple(b['meter'])))
    guitar = project['arrangements']['guitar']
    arr = arrange_piano_v2(source)
    case.assertTrue(arr.notes)
    case.assertTrue(guitar['default_pattern_actions'])
    for b in bars:
        a, z = b['start_tick'], b['end_tick']
        case.assertEqual(any(a <= n['start_tick'] < z for n in guitar['notes']), not b['pickup'])
        case.assertEqual(any(a <= n['on_tick'] < z for n in arr.notes), not b['pickup'])
    for instrument in (None, 'guitar'):
        xml = build_xml(project, instrument)
        report = inspect_xml(xml, bars, instrument)
        case.assertTrue(report['valid'], report)
    notation = plan(source, arr)
    readback(score(source, notation), source, arr, notation)
    case.assertEqual(clock['measure_timeline'], bars)
    check_print_grid(case, project, bars)
    check_follow(case, project, bars)


def check_print_grid(case, project, bars):
    # 打印时弱起显示为“弱起”，接着从纸面第 1 小节计数。跟谱仍保留全部演奏序号。
    for b in bars:
        root = ET.fromstring(render_row(project, [b], guitar=True))
        label = '弱起' if b['pickup'] else str(b['number'] - 1)
        if b['meter'] == [2, 4]:
            label += ' 2/4'
        case.assertEqual(root.findtext(NS + 'text'), label)
        unit = dict(number=b['number'], left=0, charts=[], voices=root.findall(NS + 'svg'),
                    tab=root.find(NS + 'g[@data-shared-tab="true"]'))
        bind_clock(unit, bars)
        case.assertEqual((unit['time_start'], unit['time_end']), (b['start_tick'], b['end_tick']))
        case.assertTrue(unit['clock_evidence'])


def check_follow(case, project, bars):
    # 使用合成纸面坐标，三个声部都由实际跟谱接口计算每次访问的小节号、时间和跳转位置。
    parts = ('guitar', 'vocal', 'piano')
    files = {part + '_pdf': dict(sha256='1' * 64, pages=len(bars)) for part in parts}
    src = SimpleNamespace(clock=SongClock(project['accepted_vocal_project']), bars=bars,
                          project=project, files=files, song_id='a' * 16,
                          timing=dict(chords=[], sections=[], midi={}))
    for part in parts:
        pages = []
        for b in bars:
            n = b['number']
            rect = [.1, .1, .9, .9]
            bar = dict(number=n, plays=[n], rect=rect, hits=[], start=b['start_tick'], end=b['end_tick'])
            if part == 'piano':
                bar['staves_y'] = [[.1, .3], [.4, .6], [.7, .9]]
            pages.append([dict(bbox=rect, bars=[bar])])
        data = assemble(src, part, [{} for _ in pages], pages)
        for b, v in zip(bars, data['visits'], strict=True):
            case.assertEqual((v['start_sec'], v['end_sec']), (b['start_seconds'], b['end_seconds']))
            case.assertEqual(visit_at(data, b['start_seconds'])['play_measure'], b['number'])
        case.assertIsNone(visit_at(data, bars[-1]['end_seconds']))


class PickupDeliveryTests(unittest.TestCase):
    def test_silent_pickup_and_middle_short_bar_share_one_clock(self):
        with TemporaryDirectory() as folder:
            arrays, track, labels = pulses()
            result = decide_joint(*joint_inputs(folder, arrays, track, labels))
            clock = make_source_clock(result, allow_review=True, include_review_head=True)
            check_downstream(self, clock, result)

