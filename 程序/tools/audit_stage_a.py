"""Read-only Stage A audit. Print only into an automatically removed staging directory."""
import argparse
import json
import re
import subprocess
import tempfile
from pathlib import Path

from approved_guitar_grips import approved, chord_key
from guitar_print_guides import chart_library
from platform_runtime import MODEL_PYTHON, PRINT_PYTHON, PROGRAM
from printed_guitar_baseline import extract, file_hash, music_hash, prepare_editor, read


def run(args):
    subprocess.run(args, cwd=PROGRAM / 'HTML', check=True, stdout=subprocess.DEVNULL)


def signature(bar):
    return [(e['at'], e['end_at'], e['root_pc'], e['quality'], e['bass_pc'], e['capo'],
             tuple(e['frets'].get(str(s), -1) for s in range(6, 0, -1))) for e in bar['events']]


def archived_folded_bars(pdf):
    """Count the house PDF's numbered visits (including labels such as '17 / 47,67')."""
    from pypdf import PdfReader

    groups = set()
    numbered = False
    def visit(text, cm, tm, font, size):
        nonlocal numbered
        label = text.strip()
        if abs(size-7.99) > .03 or not label:
            return
        numbered |= bool(re.match(r'^\d{2,}(?:\s|$)', label))
        match = re.match(r'^(\d+(?: *[/,] *\d+)+)', label)
        if match:
            numbers = tuple(map(int, re.split(r'[/,]', match[1])))
            # Short meter captions also use a slash at this font size.
            if numbers != (4, 8) and all(b-a >= 4 for a,b in zip(numbers, numbers[1:])):
                groups.add(numbers)
    for page in PdfReader(pdf).pages:
        page.extract_text(visitor_text=visit)
    if not numbered:
        raise ValueError(f'没有读到可核对的纸面小节编号：{pdf}')
    return sum(len(group)-1 for group in groups)


def audit(source, editor=False, print_pdf=False):
    song = source.parents[2].name
    with tempfile.TemporaryDirectory(dir=PROGRAM / 'HTML/runtime', prefix='.stage-a-') as temp:
        stage = Path(temp)
        prepared = stage / 'prepared'
        run([MODEL_PYTHON, '-B', 'scripts/prepare_print_source.py', '--source', source.parent,
             '--output', prepared])
        project = read(prepared / 'project.json')
        plan = read(prepared / 'guitar/repeat_plan.json')
        bars = project['harmony_v2']['measures']
        timeline = plan['actual_measure_timeline']
        keys = [signature(bar) for bar in bars]
        library = approved()
        assert (len(library), sum(map(len, library.values()))) == (114, 132)
        for bar in bars:
            for e in bar['events']:
                frets = tuple(e['frets'].get(str(s), -1) for s in range(6, 0, -1))
                assert library[chord_key(e['shape_name'])][frets]['id'] == e['grip_id']
        guides = chart_library(project)
        for g in guides['grips'].values():
            assert tuple(g['frets'].get(s, -1) for s in range(6, 0, -1)) in library[chord_key(g['name'])]
        variants = {(v['canonical_measure'], v['source_measure'])
                    for group in plan.get('repeat_groups', ()) for v in group.get('variant_bars', ())}
        if plan.get('blocks'):
            groups = [(b['canonical_first'], [o['first'] for o in b['occurrences']], b['length_bars'])
                      for b in plan['blocks']]
        else:
            groups = [(b['starts'][0]+1, [s+1 for s in b['starts']], b['length'])
                      for b in project['guitar_performance_edition']['blocks']]
        seen = []
        for first, starts, size in groups:
            for start in starts:
                for i in range(size):
                    seen.append(start+i)
                    if (first+i, start+i) in variants:
                        continue
                    a, b = first+i-1, start+i-1
                    assert timeline[a]['meter'] == timeline[b]['meter']
                    assert bars[a]['end_tick']-bars[a]['start_tick'] == bars[b]['end_tick']-bars[b]['start_tick']
                    assert keys[a] == keys[b], (song, a+1, b+1)
        assert sorted(seen) == list(range(1, len(bars)+1))
        ending = next((b for b in reversed(bars) if b['events']), None)
        last = ending['events'][-1]
        folded = len(bars)-sum(g[2] for g in groups)
        if plan.get('blocks'):
            assert folded-len(variants) == plan['saved_bars']
        result = dict(song=song, bars=len(bars), folded=folded, saved=folded-len(variants),
                      chord_slots=sum(map(len, keys)), guide_spans=len(guides['spans']),
                      groups=([(g['canonical_first'], g['second_first'], g['length_bars'])
                               for g in plan['repeat_groups']] if plan.get('blocks') else
                              [(starts, size) for _, starts, size in groups if len(starts)>1]),
                      variants=sorted(variants), tonic=last['quality'] in ('','m')
                      and last['root_pc']==last['bass_pc']==ending['harmonic_tonic_pc'])
        if print_pdf or editor:
            run([PRINT_PYTHON, '-B', '-m', 'printing.engine', '--source', prepared,
                 '--output', stage/'printed'])
            pdf, = (stage/'printed').glob('*.pdf')
            report = read(stage/'printed/verification.json')
            assert report['passed'], report
            (stage/'身份.json').write_text(json.dumps(dict(song=song, pdf=file_hash(pdf),
                                                    pages=report['pages'])), encoding='utf8')
            result['music_hash'] = music_hash(extract(stage, pdf))
            if editor:
                directory = stage/'binding'
                prepare_editor(PROGRAM, directory, source, pdf, song)
                bound = read(directory/'演奏基准.json')
                assert file_hash(prepared/'guitar/repeat_plan.json') == bound['route_sha256']
                assert result['music_hash'] == music_hash(bound)
                result['editor_bound'] = True
        return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('songs', nargs='*', help='Exact song directory names. Defaults to the full library.')
    parser.add_argument('--editor', action='store_true', help='Bind an editor to each temporary official PDF.')
    parser.add_argument('--print-pdf', action='store_true', help='Run the official printer and read back the score.')
    parser.add_argument('--historical-pdfs', nargs=2, type=Path, metavar=('ORIGINAL', 'PRE_FIX'),
                        help='Read printed visit labels from two historical song directories.')
    args = parser.parse_args()
    library = PROGRAM.parent/'可编辑工程'
    for folder in sorted(library.iterdir()):
        if not folder.is_dir() or args.songs and folder.name not in args.songs:
            continue
        source, = folder.glob('*/score/project.json')
        result = audit(source, args.editor, args.print_pdf)
        if args.historical_pdfs:
            result['historical_folded'] = [archived_folded_bars(root/folder.name/'吉他伴奏谱.pdf')
                                           for root in args.historical_pdfs]
        print(json.dumps(result, ensure_ascii=False), flush=True)
