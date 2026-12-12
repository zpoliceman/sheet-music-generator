"""按个人选库检查实际印出的和弦名与六根弦。品数均相对变调夹。"""
import json
from functools import lru_cache
from pathlib import Path
import re


CONFIG = Path(__file__).resolve().parents[1] / 'config/approved_guitar_grips.json'
PITCH = dict(C=0, D=2, E=4, F=5, G=7, A=9, B=11)


def chord_key(name):
    text = name.replace('♯', '#').replace('♭', 'b').strip()
    match = re.fullmatch(r'([A-G])([#b]?)([^/]*)(?:/([A-G])([#b]?))?', text)
    if not match:
        raise ValueError(f'无法核对和弦名 {name}')
    def pitch(letter, accidental):
        return (PITCH[letter] + {'': 0, '#': 1, 'b': -1}[accidental]) % 12
    root = pitch(match[1], match[2])
    quality = 'm7b5' if match[3] == 'm7-5' else match[3]
    return root, quality, pitch(match[4], match[5]) if match[4] else root


@lru_cache(maxsize=1)
def approved():
    if not CONFIG.is_file():
        return None
    doc = json.loads(CONFIG.read_bytes())
    groups = {}
    for row in doc['指型']:
        key = row['root_pc'], row['quality'], row['bass_pc']
        frets = tuple(row['frets_6_to_1'])
        if chord_key(row['和弦名']) != key or len(frets) != 6 or any(type(f) != int or not -1 <= f <= 20 for f in frets):
            raise ValueError(f"已选指型库记录无效 {row['id']}")
        group = groups.setdefault(key, {})
        if frets in group:
            raise ValueError(f"已选指型重复 {row['id']}")
        group[frets] = row
    if sum(map(len, groups.values())) != doc['指型数'] or len(groups) != doc['和弦及转位数']:
        raise ValueError('已选指型库数量不符')
    return groups


def diagram_start_fret(frets):
    positive = [f for f in frets.values() if f > 0]
    return 1 if max(positive, default=0) <= 4 else min(positive)


def approved_fingering(row):
    positive = [f for f in row['frets_6_to_1'] if f > 0]
    return dict(position=min(positive, default=1),
                span=max(positive, default=0) - min(positive, default=0),
                barre=list(row['横按']) if row['横按'] else None,
                fingers=dict(row['建议手指_按弦号']), finger_count=row['finger_count'])


def require_printed(name, strings, location):
    groups = approved()
    if groups is None:
        return
    by_string = {int(s): f for s, f in strings}
    if set(by_string) != set(range(1, 7)):
        raise ValueError(f'{location} 的 {name} 没有读到六根弦')
    frets = tuple(by_string[s] for s in range(6, 0, -1))
    row = groups.get(chord_key(name), {}).get(frets)
    if row is None:
        raise ValueError(f'{location} 的 {name} 指型未获选，六弦到一弦为 {frets}')
    return row
