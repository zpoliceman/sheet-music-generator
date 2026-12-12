"""Evaluate the private guitar realization. The source and its repeat plan are read-only."""
import argparse
from collections import Counter
import json
from pathlib import Path
from time import perf_counter

from guitar_print_guides import chart_library
from harmony_v2_guitar import apply


def evaluate(path):
    project = json.loads(path.read_bytes())
    repeat_file = path.parent / 'guitar/repeat_plan.json'
    repeat = json.loads(repeat_file.read_bytes()) if repeat_file.exists() else None
    started = perf_counter()
    harmony = apply(project, repeat_plan=repeat)
    elapsed = perf_counter() - started
    guide = chart_library(project)
    return dict(project=str(path), digest=harmony['digest'], seconds=round(elapsed, 3),
                printed_spans=len(guide['spans']), measures=len(harmony['measures']),
                adjustments=Counter(item['kind'] for item in harmony['playability_adjustments']),
                capo_suggestions=[{k:s[k] for k in ('scope','start_tick','end_tick','current_capo',
                                  'recommended_capo','keep_current','reason')}
                                  for s in harmony['capo_suggestions']])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=['round3'], required=True)
    parser.add_argument('--project', type=Path, help='Evaluate one editable project.json')
    args = parser.parse_args()
    library = Path(__file__).resolve().parents[2] / '可编辑工程'
    paths = [args.project] if args.project else sorted(library.glob('*/*/score/project.json'))
    if not paths:
        parser.error('没有找到可评估的工程')
    print(json.dumps([evaluate(path) for path in paths], ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
