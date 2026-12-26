"""Piano key geometry, player profiles and a continuous, bounded fingering search.

One note is one physical depression. Its on_tick, key_up_tick and written_end_tick
are independent of the pedal. Hands are "left" and "right". Set fixed_finger
only for a mandatory assignment. The solver replaces previous suggested fingers.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations, product
from math import dist, inf, isfinite
from types import MappingProxyType
from typing import NamedTuple

OCTAVE_MM = 165.2
WHITE_PITCH_MM = 23.6
WHITE_FRONT_MM = 50.0
BLACK_BASE_MM = 11.5
BLACK_TOP_MM = 10.0
BLACK_HEIGHT_MM = 13.0
BLACK_LENGTH_MM = 95.0
HANDS = ("left", "right")


class KeyGeometry(NamedTuple):
    x_mm: float
    y_min_mm: float
    y_max_mm: float
    z_mm: float
    is_black: bool
    white_index: int


def _keyboard():
    # x starts at A0's left edge, y at the key front. Black keys index
    # the white immediately to their left. Equal rear white widths within
    # each CDE/FGAB group are a modelling choice, not a DIN tolerance.
    keys = {}
    index = -1
    offsets = {1: (3, 1), 3: (3, 2), 6: (4, 1), 8: (4, 2), 10: (4, 3)}
    for pitch in range(21, 109):
        pc = pitch % 12
        if pc not in offsets:
            index += 1
            keys[pitch] = KeyGeometry(round((index + .5) * WHITE_PITCH_MM, 8),
                                      0., WHITE_FRONT_MM, 0., False, index)
        else:
            count, position = offsets[pc]
            rear_width = (count * WHITE_PITCH_MM - (count - 1) * BLACK_BASE_MM) / count
            left_edge = (index + 1 - position) * WHITE_PITCH_MM
            x = left_edge + position * (rear_width + BLACK_BASE_MM) - BLACK_BASE_MM / 2
            keys[pitch] = KeyGeometry(round(x, 8), WHITE_FRONT_MM, WHITE_FRONT_MM + BLACK_LENGTH_MM,
                                      BLACK_HEIGHT_MM, True, index)
    return MappingProxyType(keys)


KEYBOARD = _keyboard()


def key_geometry(pitch_midi):
    if type(pitch_midi) is not int or pitch_midi not in KEYBOARD:
        raise ValueError(f"钢琴键号 {pitch_midi} 超出 21 至 108")
    return KEYBOARD[pitch_midi]


def contact(note):
    key = key_geometry(note["pitch_midi"])
    y = note.get("y_mm", 65. if key.is_black else 30.)
    if not isinstance(y, (int, float)) or not key.y_min_mm <= y <= key.y_max_mm:
        raise ValueError("落指位置超出键面可用区域")
    return key.x_mm, y, key.z_mm


# (hard limit, preferred limit), indexed by anatomical finger number.
PAIR_LIMITS = MappingProxyType({
    (1, 2): (7, 5), (1, 3): (9, 7), (1, 4): (10, 8), (1, 5): (10, 9),
    (2, 3): (3, 2), (2, 4): (5, 4), (2, 5): (7, 6),
    (3, 4): (3, 2), (3, 5): (5, 4), (4, 5): (3, 2),
})


@dataclass(frozen=True)
class PlayerProfile:
    name: str
    comfortable: tuple[int, int]
    max_semitones: int
    max_mm: float
    left_keys: int
    right_keys: int
    pairs: MappingProxyType

    def capacity(self, hand):
        return self.left_keys if hand == "left" else self.right_keys


# Keep the non-thumb limits conservative. Allow a full 1-5 octave only
# in the advanced profile.
PROFILES = MappingProxyType({
    "small_hand": PlayerProfile("small_hand", (7, 8), 9, 125., 3, 3, MappingProxyType({
        k: (min(h, 9), min(p, 8)) for k, (h, p) in PAIR_LIMITS.items()})),
    "standard_easy": PlayerProfile("standard_easy", (7, 9), 10, 145., 3, 4, PAIR_LIMITS),
    "advanced": PlayerProfile("advanced", (9, 10), 12, 166., 5, 5, MappingProxyType({
        **PAIR_LIMITS, (1, 5): (12, 10), (1, 4): (11, 9)})),
})
DEFAULT_PROFILE = "standard_easy"
# Normalised lateral reach from the palm centre, for the left hand.
REACH = (0., 1., .42, 0., -.45, -1.)
MOVE_BANDS = ((50, 90), (100, 140), (165, 220), (250, 320), (330, 450))


def get_profile(profile=DEFAULT_PROFILE):
    return profile if isinstance(profile, PlayerProfile) else PROFILES[profile]


def minimum_move_ms(distance_mm, attacks=1):
    if distance_mm < 0 or not isfinite(distance_mm):
        raise ValueError("无效的换位距离")
    base = 0 if distance_mm < 20 else next((ms for edge, ms in MOVE_BANDS
                                          if distance_mm <= edge + 1e-9), inf)
    return base + (50 if attacks >= 3 else 0)


class FingeringError(ValueError):
    def __init__(self, tick, hand, code, detail):
        self.tick, self.hand, self.code, self.detail = tick, hand, code, detail
        super().__init__(f"{tick} tick / {hand} / {code} / {detail}")


@dataclass(slots=True)
class _Path:
    cost: float
    palm: float
    held: tuple                # (input index, finger) at the previous attack
    last: tuple                # new attacks only
    stretched: bool
    parent: _Path | None


def _first_palm(xs, fingers, hand, radius):
    sign = 1 if hand == "left" else -1
    # Match the serialized Python 3.11 value. Float sum() changed in 3.12.
    total = 0.0
    for x, f in zip(xs, fingers):
        total += x - sign * radius * REACH[f]
    ideal = total / len(xs)
    return min(xs[0] + radius, max(xs[-1] - radius, ideal))


def _options(live, notes, hand, model, tick):
    if len(live) > model.capacity(hand):
        raise FingeringError(tick, hand, "KEY_COUNT", f"同时实按 {len(live)} 键")
    pitches = [notes[i]["pitch_midi"] for i in live]
    points = [contact(notes[i]) for i in live]
    pairs = list(combinations(range(len(live)), 2))
    span = pitches[-1] - pitches[0]
    mm = max((dist(points[a], points[b]) for a, b in pairs), default=0.)
    if span > model.max_semitones or mm > model.max_mm + 1e-8:
        raise FingeringError(tick, hand, "HAND_SPAN", f"{span} 半音，{mm:.3f} mm")
    xs = [pt[0] for pt in points]
    options = []
    for order in combinations(range(1, 6), len(live)):
        fingers = order[::-1] if hand == "left" else order
        assignment = tuple(zip(live, fingers))
        if any(notes[i].get("fixed_finger", f) != f for i, f in assignment):
            continue
        penalty = 0.
        for a, b in pairs:
            hard, preferred = model.pairs[tuple(sorted((fingers[a], fingers[b])))]
            interval = pitches[b] - pitches[a]
            if interval > hard:
                break
            penalty += .28 * max(0, interval - preferred) ** 2
        else:
            for i, f in assignment:
                if notes[i]["on_tick"] == tick:
                    penalty += .12 * abs(3 - f)
                    if f in (1, 5) and KEYBOARD[notes[i]["pitch_midi"]].is_black:
                        penalty += .85
            palm = _first_palm(xs, fingers, hand, model.max_mm / 2)
            penalty += .15 * max(0, span - model.comfortable[0]) ** 2
            stretched = span > model.comfortable[1] or mm > .93 * model.max_mm
            options.append((assignment, palm, penalty, stretched))
    if not options:
        raise FingeringError(tick, hand, "FINGER_SPAN", "指序、固定指号或指对跨度不满足限制")
    return options, xs


def _continuity(notes, prev, attacks, elapsed):
    cost = 0.
    for (i, f), (j, g) in product(prev, attacks):
        a, b = notes[i], notes[j]
        delta = abs(a["pitch_midi"] - b["pitch_midi"])
        if f == g and delta and elapsed < .35:
            cost += (1 - elapsed / .35) * (.6 + .2 * delta)
        if {f, g} == {4, 5} and elapsed < .38:
            cost += .8
        if a.get("voice", a.get("role")) == b.get("voice", b.get("role")):
            if not delta and f == g:
                cost -= .25
            elif 0 < delta <= 2 and abs(f - g) == 1:
                cost -= .3
    return cost


def _step(notes, hand, live, tick, paths, clock, model, width, up):
    shapes, xs = _options(live, notes, hand, model, tick)
    best = {}
    failure = ("HELD_FINGER", "保持音要求保留原指号，当前手位无法按到新音")
    now = clock.seconds(tick)
    gap = (now - clock.seconds(up)) * 1000 if up is not None else inf
    shortest = inf
    for prev in paths:
        locked = {i: f for i, f in prev.held if notes[i]["key_up_tick"] > tick}
        elapsed = now - clock.seconds(notes[prev.last[0][0]]["on_tick"]) if prev.last else inf
        for assignment, centre, penalty, stretched in shapes:
            if any(i in locked and locked[i] != f for i, f in assignment):
                continue
            attacks = tuple((i, f) for i, f in assignment if i not in locked)
            # A held key anchors the hand. Releasing a different finger
            # cannot start a free jump of the entire hand.
            palm = prev.palm if locked else centre
            if max(palm - xs[0], xs[-1] - palm) > model.max_mm / 2 + 1e-8:
                continue
            travel = abs(palm - prev.palm) if prev.last else 0.
            need = minimum_move_ms(travel, len(attacks))
            if need == inf or gap + 1e-7 < need:
                if travel < shortest:
                    shortest = travel
                    failure = (("MOVE_DISTANCE", f"最短换位 {travel:.3f} mm，超过 330 mm")
                               if need == inf else
                               ("MOVE_TIME", f"从 {up} tick 松键后可用 {gap:.3f} ms，"
                                             f"换位 {travel:.3f} mm，需 {need} ms"))
                continue
            cost = (prev.cost + penalty + travel / 65 + 2. * (prev.stretched and stretched)
                    + _continuity(notes, prev.last, attacks, elapsed))
            key = assignment, palm
            if key not in best or best[key].cost > cost:
                best[key] = _Path(cost, palm, assignment, attacks, stretched, prev)
    if not best:
        raise FingeringError(tick, hand, *failure)
    return sorted(best.values(), key=lambda path: path.cost)[:width]


def solve_fingering(notes, clock, profile=DEFAULT_PROFILE, *, beam_width=128, allow_crossing=False):
    """Return copies in input order or raise FingeringError at the first infeasible attack.

    With hands already specified, cross-hand constraints depend only on keys
    and contact depth. Thus two per-hand beams minimise the additive cost
    without discarding low-cost pairs in a Cartesian product of both hands.
    """
    if not 64 <= beam_width <= 256:
        raise ValueError("搜索宽度应在 64 至 256 之间")
    model = get_profile(profile)
    result = [dict(n) for n in notes]
    groups = defaultdict(list)
    for i, n in enumerate(result):
        hand, tick = n["hand"], n["on_tick"]
        if hand not in HANDS:
            raise FingeringError(tick, hand, "HAND", "手别应为 left 或 right")
        if (any(type(n[k]) is not int for k in ("on_tick", "key_up_tick", "written_end_tick"))
                or not 0 <= tick < min(n["key_up_tick"], n["written_end_tick"])
                or max(n["key_up_tick"], n["written_end_tick"]) > clock.total_ticks):
            raise FingeringError(tick, hand, "TIME_RANGE", "落键、松键或记谱终点越界")
        try:
            contact(n)
        except ValueError as exc:
            raise FingeringError(tick, hand, "KEY_RANGE", str(exc)) from exc
        if n.get("finger_changes"):
            raise FingeringError(n["finger_changes"][0]["tick"], hand, "FINGER_CHANGE",
                                  "一次实按必须使用同一指号")
        groups[tick].append(i)
    paths = {h: [_Path(0., 0., (), (), False, None)] for h in HANDS}
    last_up = {}
    released = {}
    down = {}
    for tick, incoming in sorted(groups.items()):
        for p, i in list(down.items()):
            h, up = result[i]["hand"], result[i]["key_up_tick"]
            if up <= tick:
                released[h] = max(released.get(h, 0), up)
                del down[p]
        for i in incoming:
            n = result[i]
            p, hand = n["pitch_midi"], n["hand"]
            if p in down:
                who = "both" if hand != result[down[p]]["hand"] else hand
                raise FingeringError(tick, who, "SAME_KEY", f"键号 {p} 仍被占用")
            if n.get("id") is not None and any(result[j].get("id") == n["id"] for j in down.values()):
                raise FingeringError(tick, hand, "NOTE_ID", f"音符 {n['id']} 仍在实按")
            if p in last_up and clock.seconds(tick) - clock.seconds(last_up[p]) < .04 - 1e-10:
                raise FingeringError(tick, hand, "REBOUND", f"键号 {p} 的回弹时间不足 40 ms")
            down[p] = i
            last_up[p] = n["key_up_tick"]
        active = {h: [i for p, i in sorted(down.items()) if result[i]["hand"] == h] for h in HANDS}
        for i, j in product(active["left"], active["right"]):
            left, right = result[i], result[j]
            if not allow_crossing and left["pitch_midi"] >= right["pitch_midi"]:
                raise FingeringError(tick, "both", "CROSSING", "左手越过右手")
            if dist(contact(left), contact(right)) < 25 - 1e-8:
                raise FingeringError(tick, "both", "INTERFERENCE", "双手落指空间不足 25 mm")
        for h in HANDS:
            if any(result[i]["hand"] == h for i in incoming):
                paths[h] = _step(result, h, active[h], tick, paths[h], clock, model, beam_width,
                                 released.get(h))
    for beam in paths.values():
        path = beam[0]
        while path.parent is not None:
            for i, finger in path.last:
                result[i].update(finger=finger, palm_x_mm=path.palm)
            path = path.parent
    return result
