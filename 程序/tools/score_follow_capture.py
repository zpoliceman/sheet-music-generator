"""Lightweight bridge usable by the isolated print interpreter."""
import json
from pathlib import Path


def capture(page, output, part):
    script = Path(__file__).with_name('score_follow_dom.js').read_text(encoding='utf8')
    rows = page.evaluate(script, part)
    (output/f'follow_{part}.json').write_text(json.dumps(rows, allow_nan=False), encoding='utf8')


def mark_vocal(xml, scene, timeline, length):
    # Tag the original glyphs by their exact pre-fit column. warp preserves
    # nonvisual attributes and Chrome supplies each final transformed location.
    for group in xml.iter():
        if not group.get('id','').startswith('vocal-measure-'):
            continue
        n = int(group.get('id').split('-')[-1])
        bar = timeline[n-1] if timeline else dict(start_tick=(n-1)*length, end_tick=n*length)
        group.attrib.update({'data-follow-bar':str(n),'data-start':str(bar['start_tick']),
                             'data-end':str(bar['end_tick'])})
        ticks = {float(g['x']):g['tick'] for b in scene.measure_boxes[n]['beats'] for g in b['glyphs']}
        for text in group.iter('{http://www.w3.org/2000/svg}text'):
            kind = {118:'vocal',106:'grace',171:'lyric'}.get(float(text.get('y')))
            x = float(text.get('x'))
            if kind and x in ticks:
                text.set('data-follow-tick',str(ticks[x]))
                text.set('data-follow-kind',kind)
