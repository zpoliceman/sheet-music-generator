"""默认演唱右手。每个动作从小节起点计时，只有 B 的弦号由左手指型决定。"""
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path

CONFIG = Path(__file__).with_name('data') / 'default_guitar_patterns.json'
VERSION = 2
POLICY_VERSION = 'v2.0'
METERS = {'4/4', '3/4', '6/8', '2/4', '4/8'}
TIMA = {6: 'T', 5: 'T', 4: 'T', 3: 'I', 2: 'M', 1: 'A'}


def meter_name(meter):
    return meter if isinstance(meter, str) else '/'.join(map(str, meter))


@dataclass(frozen=True)
class Pattern:
    id: str
    meter: str
    steps: tuple
    min_bpm: int = 0
    max_bpm: int = 1000
    requires_flow: bool = False
    above_bpm: int = 0

    @property
    def strum(self):
        return self.id.startswith('D_STRUM_')

    def suitable(self, bpm, flow=False):
        return (self.min_bpm <= bpm <= self.max_bpm and bpm > self.above_bpm
                and (not self.requires_flow or flow))

    def slots(self, length, pickup=False):
        """弱起取小节尾部，尾小节取头部。被左边界截去起音的格子不重复拨响。"""
        total = sum(t for _, t in self.steps)
        at = min(0, length-total) if pickup else 0
        for token, ticks in self.steps:
            if 0 <= at < length:
                yield at, token, min(ticks, length-at)
            at += ticks


def load_patterns(path=CONFIG):
    raw = path.read_bytes()
    doc = json.loads(raw)
    if doc['version'] != VERSION or doc['ppq'] != 480:
        raise ValueError('默认节奏库版本或拍分辨率错误')
    patterns = {}
    for row in doc['patterns']:
        key, meter = row['id'], row['meter']
        prefix = 'D_STRUM_' if key.startswith('D_STRUM_') else 'D_ARP_'
        if (key in patterns or meter not in METERS
                or not key.startswith(prefix + meter.replace('/', '_') + '_')):
            raise ValueError(f'重复或无效的默认型 {key}')
        steps = tuple(tuple(step) for step in row['steps'])
        n, d = map(int, meter.split('/'))
        tokens = {'DA', 'UH', 'air', 'hold'} if prefix == 'D_STRUM_' else {'B','3','2','1','1+2','3+2+1'}
        if (any(token not in tokens or type(t) is not int or t not in (120,240,480,720)
                for token,t in steps) or sum(t for _,t in steps) != n*1920//d
                or steps[0][0] != ('DA' if prefix == 'D_STRUM_' else 'B')
                or meter == '6/8' and row.get('grouping') != [3,3]):
            raise ValueError(f'非法动作、分组或小节总时值 {key}')
        patterns[key] = Pattern(key, meter, steps, row.get('min_bpm', 0), row.get('max_bpm', 1000),
                                row.get('requires_flow', False),row.get('above_bpm',0))
    if {(p.meter, p.strum) for p in patterns.values()} != {(m, s) for m in METERS for s in (False, True)}:
        raise ValueError('每种拍号都需要分解与扫弦')
    return patterns, sha256(raw).hexdigest()


def for_meter(pattern, meter, bpm, library):
    """临时变拍只改变该小节的具体弦序，保留段落的分解或扫弦选择。"""
    if pattern.meter == meter:
        return pattern
    return next(p for p in library.values() if p.strum == pattern.strum and p.meter == meter
                and p.suitable(bpm))
