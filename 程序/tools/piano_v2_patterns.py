"""以小节为相位基准，在实际和声窗内展开钢琴动作。每格为一个十六分音符。"""
from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path

from score_export import PPQ

GRID = PPQ // 4
FLOW_LIMIT_HZ = 5.0
LIBRARY_PATH = Path(__file__).with_name("data") / "piano_v2_patterns.json"


def meter_name(meter):
    return meter if isinstance(meter, str) else f"{meter[0]}/{meter[1]}"


@dataclass(frozen=True)
class Pattern:
    id: str
    meters: tuple
    groups: tuple
    energy: float
    pedal: str
    left: tuple
    right: tuple
    max_bpm: float = float("inf")
    above_bpm: float = 0

    def suitable(self, bpm):
        return self.above_bpm < bpm <= self.max_bpm and (
            self.id != "P4_SLOW_FLOW_16" or 4 * bpm / 60 <= FLOW_LIMIT_HZ)


@lru_cache(maxsize=1)
def load_patterns():
    data = json.loads(LIBRARY_PATH.read_bytes())
    if data["unit_ticks"] != GRID:
        raise ValueError("织体格长与演奏时钟不一致")
    patterns = {}
    for row in data["patterns"]:
        for key in ("meters", "groups"):
            row[key] = tuple(row[key])
        for hand, tokens in (("left", "BFO"), ("right", "LMHDTQ")):
            pairs = tuple((int(a), b) for a, b in (item.split(":") for item in row[hand].split()))
            slots = [a for a, _ in pairs]
            if (slots != sorted(set(slots)) or not 0 <= slots[0] <= slots[-1] < sum(row["groups"])
                    or any(b not in set(tokens) for _, b in pairs)):
                raise ValueError(f"{row['id']} 的{hand}动作无效")
            row[hand] = pairs
        pat = Pattern(**row)
        for meter in pat.meters:
            n, d = map(int, meter.split("/"))
            if sum(pat.groups) * d != n * 16:
                raise ValueError(f"{pat.id} 分组与拍号不符")
        if pat.id in patterns:
            raise ValueError(f"织体编号重复 {pat.id}")
        patterns[pat.id] = pat
    return patterns


def for_meter(meter, bpm):
    return [p for p in load_patterns().values() if meter_name(meter) in p.meters and p.suitable(bpm)]


def adapt_pattern(main, meter, bpm):
    options = for_meter(meter, bpm)
    if main in options:
        return main
    return min(options, key=lambda p: (abs(main.energy - p.energy), p.id))


def silent(chord):
    return chord.get("rest") or chord.get("sounding_name") in ("N.C.", "N.C", "NC")


def phase_origin(bar):
    n, d = map(int, meter_name(bar["meter"]).split("/"))
    length = 4 * PPQ * n // d
    return (bar["end_tick"] - length if bar.get("pickup") and bar["end_tick"] - bar["start_tick"] < length
            else bar["start_tick"])


def first_slot(bar, start):
    return start + (bar["start_tick"] - start) % GRID


def realize_bar(bar, chords, pattern, *, thin=False, bpm=90, progressive=False):
    """B 取正式低音，F 取五度，O 回到上方根音。L/M/H 为分解音，D/T/Q 为二至四音。"""
    if isinstance(pattern, str):
        pattern = load_patterns()[pattern]
    if meter_name(bar["meter"]) not in pattern.meters or not pattern.suitable(bpm):
        raise ValueError("当前拍号或速度不适合此织体")
    phase = phase_origin(bar)
    length = sum(pattern.groups)
    # 先展开整小节，随后换和弦。弱起取尾部，超长小节沿用同一节拍相位。
    actions = []
    for chord in chords:
        a, z = max(chord["start_tick"], bar["start_tick"]), min(chord["end_tick"], bar["end_tick"])
        start = first_slot(bar, a)
        if silent(chord) or start + GRID > z:
            continue
        for hand in ("left", "right"):
            tokens = dict(getattr(pattern, hand))
            slots = {}
            for tick in range(start, z - GRID + 1, GRID):
                unit = (tick - phase) // GRID % length
                token = tokens.get(unit)
                if token is None:
                    continue
                if hand == "right":
                    if thin and not progressive and unit % pattern.groups[0] and unit % 4 != 0:
                        continue
                    if token == "Q" and (thin or bpm > 80 or unit or (bar["number"] - 1) % 4):
                        token = "T"
                    if thin and token == "T":
                        token = "D"
                slots[tick] = token
            if hand == "left":
                slots[start] = "B"
            elif (a > bar["start_tick"] or not slots) and start not in slots:
                slots[start] = "D"
            # 和声边界有独立低音，避免相邻的装饰音挤占换位时间。
            ticks = sorted(slots)
            if len(ticks) > 1 and ticks[1] - start == GRID and (
                    hand == "left" or pattern.id != "P4_SLOW_FLOW_16"):
                ticks.pop(1)
            for i, tick in enumerate(ticks):
                end = ticks[i + 1] if i + 1 < len(ticks) else z
                token = slots[tick]
                if pattern.pedal == "syncopated" and hand == "right":
                    end = min(end, tick + 2 * GRID)
                unit = (tick - phase) // GRID % length
                strong = unit == 0 or (pattern.groups == (6, 6) and unit == 6) or (length == 16 and unit == 8)
                actions.append(dict(hand=hand, token=token, on_tick=tick, written_end_tick=end,
                                    chord=chord, strong=strong, unit=unit))
    return sorted(actions, key=lambda a: (a["on_tick"], a["hand"]))
