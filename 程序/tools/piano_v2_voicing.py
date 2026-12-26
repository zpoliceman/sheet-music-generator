"""只读实际响音和弦，分别选择低音八度、右手转位和器乐旋律八度。"""
from collections import defaultdict
from functools import lru_cache
from itertools import combinations, product
from math import dist

from accompaniment_analysis import CHORD_TYPES
from piano_v2_fingering import PROFILES, contact


def bass_pc(chord):
    bass = chord.get("bass_pc")
    return chord["root_pc"] if bass is None else bass


def pitch_classes(chord):
    return tuple((chord["root_pc"] + step) % 12 for step in CHORD_TYPES[chord["quality"]])


def priority(chord):
    """先保留定义性质的音。低音已有根音时，普通五度和重复根音可以省去。"""
    root = chord["root_pc"]
    intervals = CHORD_TYPES[chord["quality"]]
    color = [i for i in intervals if i not in (0, 7)]
    if bass_pc(chord) != root:
        color.insert(1, 0)
    return tuple(dict.fromkeys((root + i) % 12 for i in (*color, 0, *intervals)))


@lru_cache(maxsize=4096)
def fits_right(pitches):
    model = PROFILES["standard_easy"]
    if not pitches or len(pitches) > model.right_keys or pitches[-1] - pitches[0] > model.max_semitones:
        return False
    points = [contact(dict(pitch_midi=p)) for p in pitches]
    pairs = list(combinations(range(len(pitches)), 2))
    if any(dist(points[i], points[j]) > model.max_mm for i, j in pairs):
        return False
    return any(all(pitches[j] - pitches[i] <= model.pairs[f[i], f[j]][0] for i, j in pairs)
               for f in combinations(range(1, 6), len(pitches)))


def inversions(chord, size=3, low=55, high=76):
    ranked = priority(chord)
    count = min(size, len(ranked))
    for length in range(count, 0, -1):
        choices = [range(low + (pc - low) % 12, high + 1, 12) for pc in ranked[:length]]
        shapes = sorted({tuple(sorted(option)) for option in product(*choices)})
        valid = [shape for shape in shapes if fits_right(shape)]
        if valid:
            return valid
    return []


def _trace(layers):
    path = []
    last = min(layers[-1], key=lambda key: (layers[-1][key][0], key))
    for layer in reversed(layers):
        path.append(last)
        last = layer[last][1]
    return path[::-1]


def bass_line(chords):
    if not chords:
        return {}
    layers = []
    for chord in chords:
        layer = {}
        for pitch in range(36 + bass_pc(chord), 49, 12):
            shift, prev = min(((value[0] + abs(pitch - p), p) for p, value in layers[-1].items()),
                              default=(0, None)) if layers else (0, None)
            layer[pitch] = (shift + .08 * abs(43 - pitch), prev)
        layers.append(layer)
    return {c["chord_id"]: p for c, p in zip(chords, _trace(layers))}


def left_pitch(token, chord, bass):
    if token == "B":
        return bass
    root = 36 + chord["root_pc"]
    if token == "O":
        return root + 12
    fifth = next((i for i in CHORD_TYPES[chord["quality"]] if i in (6, 7, 8)), 0)
    target = root + fifth
    if target <= bass:
        target += 12
    return target - 12 if target > 60 else target


@lru_cache(maxsize=8192)
def motion(old, new):
    # 两组等长时，从低到高一一配对就是最小总位移。
    if len(old) > len(new):
        old, new = new, old
    distance = min(sum(abs(a - b) for a, b in zip(old, group))
                   for group in combinations(new, len(old)))
    return distance - 1.25 * len(set(old) & set(new))


def voice_leading(chords, bars, vocals):
    """每个响音窗建立转位候选，沿整曲回溯最低代价路径。"""
    if not chords:
        return {}
    layers = []
    # 按当前和下一小节的人声主音分布，估算保持某个高声部的连续复读风险。
    unison = []
    for i, row in enumerate(bars):
        z = bars[min(i + 1, len(bars) - 1)]["end_tick"]
        upcoming = [v for v in vocals if row["start_tick"] <= v["start_tick"] < z]
        counts = defaultdict(int)
        for v in upcoming:
            counts[v["pitch_midi"]] += 1
        unison.append({p: count / len(upcoming) for p, count in counts.items()})
    for c in chords:
        bar = bars[c["measure"] - 1]
        singing = [n for n in vocals if n["start_tick"] < c["end_tick"]
                   and n["start_tick"] + n["duration_ticks"] > c["start_tick"]]
        pitches = set(pitch_classes(c))
        layer = {}
        for shape in inversions(c):
            height = 63 if bar["thin"] else 68 if bar["energy"] > .65 else 66
            local = .24 * abs(shape[-1] - height) + .35 * max(0, shape[-1] - shape[0] - 8)
            local += 2. * unison[c["measure"] - 1].get(shape[-1], 0.)
            for n in singing:
                p = n["pitch_midi"]
                if shape[-1] == p:
                    local += 4.5 if n["start_tick"] == c["start_tick"] else 1.25
                if p % 12 not in pitches and any(abs(q - p) == 1 for q in shape):
                    local += 3.2
            prev_cost, prev = min((v[0] + motion(q, shape), q) for q, v in layers[-1].items()) if layers else (0, None)
            layer[shape] = prev_cost + local, prev
        layers.append(layer)
    return {c["chord_id"]: shape for c, shape in zip(chords, _trace(layers))}


def right_pitches(token, chord, shape, singing=(), *, thin=False):
    if token == "Q" and len(pitch_classes(chord)) >= 4:
        options = inversions(chord, 4)
        shape = min(options, key=lambda p: (motion(shape, p), abs(p[-1] - 68)))
    pcs = pitch_classes(chord)
    allowed = [p for p in shape if not any(abs(p - n) == 1 and n % 12 not in pcs for n in singing)]
    safe = [p for p in allowed if p not in singing]
    if not safe:
        safe = [p for p in range(55, 77) if p % 12 in pcs and
                all(p != n and (n % 12 in pcs or abs(p - n) != 1) for n in singing)]
        safe = [min(safe, key=lambda p: abs(p - shape[0]))] if safe else list(shape[:1])
    if token in ("L", "M", "H"):
        target = shape[{"L": 0, "M": len(shape) // 2, "H": -1}[token]]
        return (min(safe, key=lambda p: (abs(p - target), p)),)
    count = {"D": 2, "T": 3, "Q": 4}[token]
    # 人声与内声同音可以保留，避免最高音跟唱。二音和弦优先保留三度和色彩音。
    ordering = priority(chord)
    for length in range(min(count, len(allowed)), 0, -1):
        choices = [v for v in combinations(allowed, length) if v[-1] not in singing]
        if choices:
            return min(choices, key=lambda v: sum(ordering.index(p % 12) for p in v)
                       + (.15 * max(0, v[-1] - 65) if thin else 0))
    return tuple(safe[:1])


def melody_octaves(rows, clock, *, voice_policy_version="3.1", precise=False):
    """以乐句为单位保持旋律方向。只有音域或跳进需要时才改变移八度量。"""
    if not rows:
        return []
    if voice_policy_version == "3.3":
        from accompaniment_policy import motif_pitches
        from itertools import groupby
        chosen = motif_pitches(rows,lambda s: range(60+s%12,85,12),
                               lambda s,p:.07*abs(p-71)+.075*abs(p-s),precise=precise)
        pitches = []
        # Separate phrase boundaries before the path search. A later guitar
        # entrance cannot change a repeated phrase's earlier register.
        for tagged, sequence in groupby(rows, key=lambda n:id(n) in chosen):
            if tagged:
                pitches.extend(chosen[id(n)] for n in sequence)
            else:
                pitches.extend(melody_octaves(list(sequence),clock,voice_policy_version="3.2"))
        return pitches
    layers = []
    for i, n in enumerate(rows):
        raw = n["source_pitch_midi"]
        layer = {}
        for p in range(60 + raw % 12, 85, 12):
            local = .07 * abs(p - 71) + .075 * abs(p - raw)
            best = (0, None)
            if i:
                prev = rows[i - 1]
                gap = clock.seconds(n["on_tick"]) - clock.seconds(prev["on_tick"])
                delta = raw - prev["source_pitch_midi"]
                def score(q):
                    jump = abs(p - q)
                    if voice_policy_version == "3.2":
                        if (gap >= 1.4 or abs(delta) > 9 or
                                n.get("phrase_id") != prev.get("phrase_id")):
                            # A register change frees the contour, but a rapid
                            # leap still needs time to move the hand. Otherwise
                            # the later fingering repair may displace one step.
                            excess = max(0, jump-12) if gap < .32 else 0
                            return layers[-1][q][0] + .42 * excess**2
                        fold = abs(p - q - delta) / 12
                        # Move a register change to the phrase boundary or the
                        # widest interval before breaking a step or repeated key.
                        weight = 480 if delta == 0 else 240 if abs(delta) <= 4 else 24
                        return (layers[-1][q][0] + weight * fold + 90 * ((p-q)*delta < 0)
                                + .06 * jump + max(0, jump - (7 if gap < .28 else 12)) ** 2 * .42)
                    contour = .48 * abs(p - q - delta) + 2 * ((p - q) * delta < 0)
                    return (layers[-1][q][0] + (contour if gap < 1.5 else 0)
                            + .06 * jump + max(0, jump - (7 if gap < .28 else 12)) ** 2 * .42)
                best = min((score(q), q) for q in layers[-1])
            layer[p] = best[0] + local, best[1]
        layers.append(layer)
    return _trace(layers)


def vocal_overlap(notes, vocals, bars):
    """按实际起音统计全曲最长连续复读和每相邻两小节的同音同起比例。"""
    top = defaultdict(int)
    for n in notes:
        if n["hand"] == "right":
            top[n["on_tick"]] = max(top[n["on_tick"]], n["pitch_midi"])
    run = longest = 0
    points = []
    for n in vocals:
        tick = n["start_tick"]
        hit = top.get(tick) == n["pitch_midi"]
        points.append((tick, hit))
        run = run + 1 if hit else 0
        longest = max(longest, run)
    windows = []
    for i, bar in enumerate(bars[:max(1, len(bars) - 1)]):
        stop = bars[min(i + 1, len(bars) - 1)]["end_tick"]
        hits = [hit for t, hit in points if bar["start_tick"] <= t < stop]
        windows.append(dict(measure=bar["number"], matches=sum(hits), total=len(hits),
                            ratio=round(sum(hits) / max(1, len(hits)), 4)))
    return dict(longest=longest, matches=sum(h for _, h in points), total=len(points), windows=windows)
