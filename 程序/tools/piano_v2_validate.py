"""Independent event replay for piano performances.

Only physical constants and profile data are shared with the solver. No
search path, simulated end time, cost, or previous 'valid' flag is trusted.
At a tick: apply CC64, release keys, strike keys, then audit the open span.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from itertools import combinations
from math import dist, isfinite

from piano_v2_fingering import DEFAULT_PROFILE, HANDS, KEYBOARD, PROFILES, REACH


def _identity(chord):
    if "root_pc" in chord:
        return chord["root_pc"], chord.get("quality", ""), chord.get("bass_pc")
    return chord.get("sounding_name", chord.get("chord_id"))


class _Replay:
    def __init__(self, clock, profile, bars, allow_crossing):
        self.clock = clock
        self.model = PROFILES[profile] if isinstance(profile, str) else profile
        self.allow_crossing = allow_crossing
        self.bars = bars
        self.starts = [b["start_tick"] for b in bars]
        self.errors = []
        self.positions = []
        self.previous_palm = {}
        self.previous_up = {}
        self.released = {}
        self.down = {}
        self.ringing = {}
        self.ends = {}
        self.pedal = False
        self.mud = {}
        self.xyz = {}
        self.reported = set()

    def error(self, tick, hand, code, detail, suggestion):
        key = tick, hand, code, detail
        if key in self.reported:
            return
        self.reported.add(key)
        if self.bars:
            i = max(0, bisect_right(self.starts, tick) - 1)
            measure = self.bars[i].get("number", i + 1)
        else:
            measure = 1 + max(0, min(self.clock.total_ticks - 1, tick)) // self.clock.bar_ticks
        self.errors.append(dict(measure=measure, tick=tick, seconds=self.clock.seconds(tick),
                                hand=hand, code=code, detail=detail, suggestion=suggestion))

    def read_note(self, i, n):
        hand = n.get("hand", "?")
        pitch, finger = n.get("pitch_midi"), n.get("finger")
        fields = [n.get(k) for k in ("on_tick", "key_up_tick", "written_end_tick")]
        if any(type(x) is not int for x in fields):
            self.error(0, hand, "TIME_RANGE", f"音符 {i} 缺少整数时刻", "补齐落键、松键和记谱终点")
            return False
        tick, up, end = fields
        ok = True
        for kind, t in zip(("落键", "松键", "记谱终点"), fields):
            if t < 0 or t > self.clock.total_ticks or (kind != "落键" and t <= tick):
                self.error(t, hand, "TIME_RANGE", f"音符 {i} 的{kind}时刻 {t} 无效", "将音符截到有效谱长内")
                ok = False
        if hand not in HANDS:
            self.error(tick, hand, "HAND", f"音符 {i} 手别无效", "指定 left 或 right")
            ok = False
        if type(finger) is not int or not 1 <= finger <= 5:
            self.error(tick, hand, "FINGER", f"音符 {i} 的指号 {finger} 无效", "指定 1 至 5 指")
            ok = False
        elif n.get("fixed_finger", finger) != finger:
            self.error(tick, hand, "FIXED_FINGER", f"音符 {i} 违反固定指号", "保留指定指法或重排声部")
        if type(pitch) is not int or pitch not in KEYBOARD:
            self.error(tick, hand, "KEY_RANGE", f"键号 {pitch} 超出 21 至 108", "移高或移低八度")
            return False
        key = KEYBOARD[pitch]
        y = n.get("y_mm", 65. if key.is_black else 30.)
        if type(y) not in (int, float) or not key.y_min_mm <= y <= key.y_max_mm:
            self.error(tick, hand, "CONTACT", f"键号 {pitch} 落点超出键面", "调整前后落指位置")
            return False
        self.xyz[i] = key.x_mm, y, key.z_mm
        for event in n.get("finger_changes", ()):
            if tick <= event["tick"] < up and event["finger"] != finger:
                self.error(event["tick"], hand, "FINGER_CHANGE", f"键号 {pitch} 从 {finger} 指改用 "
                           f"{event['finger']} 指", "保持原指至松键")
        return ok

    def cc(self, tick, value):
        self.pedal = value >= 64
        if not self.pedal:
            for i in self.ringing.keys() - self.down.keys():
                self.ends[i] = tick
                del self.ringing[i]

    def release(self, tick, i):
        n = self.down.pop(i)
        self.previous_up[n["hand"]] = tick
        self.released[n["pitch_midi"]] = tick
        if not self.pedal:
            self.ends[i] = tick
            del self.ringing[i]

    def strike(self, tick, i, n):
        hand, p = n["hand"], n["pitch_midi"]
        if p in self.released:
            delay = (self.clock.seconds(tick) - self.clock.seconds(self.released[p])) * 1000
            if delay < 40 - 1e-7:
                self.error(tick, hand, "REBOUND", f"键号 {p} 仅回弹 {delay:.3f} ms",
                           "提前松键或把下一次起音推迟到至少 40 ms 后")
        for j, m in self.down.items():
            q = m["pitch_midi"]
            both = hand != m["hand"]
            if n.get("id") is not None and n["id"] == m.get("id") and (
                    n["finger"] != m["finger"] or both):
                self.error(tick, hand, "FINGER_CHANGE", f"保持音 {n['id']} 中途换指", "保留首次落键指号")
            elif n.get("id") is not None and n["id"] == m.get("id"):
                self.error(tick, hand, "NOTE_ID", f"重复使用实按音编号 {n['id']}", "为独立起音分配不同编号")
            if p == q:
                self.error(tick, "both" if both else hand, "SAME_KEY", f"键号 {p} 仍被占用",
                           "合并同音，或松键后留出回弹时间")
                continue
            mm = dist(self.xyz[i], self.xyz[j])
            if both:
                left, right = (p, q) if hand == "left" else (q, p)
                if left > right and not self.allow_crossing:
                    self.error(tick, "both", "CROSSING", f"左手 {left} 高于右手 {right}", "对调声部或移动八度")
                if mm < 25 - 1e-8:
                    self.error(tick, "both", "INTERFERENCE", f"键号 {left} 与 {right} 落点相隔 {mm:.3f} mm",
                               "错开前后落点或将邻音交给一只手")
                continue
            low, high = (n, m) if p < q else (m, n)
            a, b = low["finger"], high["finger"]
            label = f"键号 {min(p,q)}、{max(p,q)}"
            if a == b:
                self.error(tick, hand, "FINGER_BUSY", f"{a} 指同时按{label}", "更换新音指号或提前松开旧音")
            elif (a > b) == (hand == "right"):
                self.error(tick, hand, "FINGER_ORDER", f"{label} 的指序为 {a}、{b}", "按自然顺序重新分指")
            if a != b:
                limit = self.model.pairs[min(a,b), max(a,b)][0]
                if abs(p - q) > limit:
                    self.error(tick, hand, "FINGER_SPAN", f"{a}、{b} 指相隔 {abs(p-q)} 半音，上限 {limit}",
                               "改用跨度较大的指对或删内声")
            if abs(p - q) > self.model.max_semitones or mm > self.model.max_mm + 1e-8:
                self.error(tick, hand, "HAND_SPAN", f"{label} 相隔 {abs(p-q)} 半音、{mm:.3f} mm",
                           "分步松键，用踏板延音或把高音移交另一只手")
        self.down[i] = self.ringing[i] = n

    def hand_position(self, tick, hand, new):
        keys = sorted((i for i, n in self.down.items() if n["hand"] == hand),
                      key=lambda i: self.down[i]["pitch_midi"])
        limit = self.model.left_keys if hand == "left" else self.model.right_keys
        if len(keys) > limit:
            self.error(tick, hand, "KEY_COUNT", f"实按 {len(keys)} 键，上限 {limit}", "先删重复音与内声")
        radius = self.model.max_mm / 2
        xs = [self.xyz[i][0] for i in keys]
        previous = self.previous_palm.get(hand)
        if len(keys) > len(new):
            palm = previous
            if any(abs(x - palm) > radius + 1e-8 for x in xs):
                self.error(tick, hand, "HELD_REACH", "保持音固定手掌后，新音超出触及范围",
                           "重排前一组指法或提前松开保持音")
        else:
            direction = -1 if hand == "right" else 1
            # Independently replay the stored low-to-high addition order.
            total = 0.0
            for i in keys:
                total += self.xyz[i][0] - direction * radius * REACH[self.down[i]["finger"]]
            palm = max(max(xs) - radius, min(min(xs) + radius, total / len(keys)))
        for i in new:
            x = self.down[i].get("palm_x_mm", palm)
            if type(x) not in (int, float) or not isfinite(x) or abs(x - palm) > 1e-6:
                self.error(tick, hand, "PALM_MISMATCH", f"给定手掌位置 {x} 与重算 {palm:.3f} mm 不符",
                           "用实际指号重新计算手位")
        travel = 0. if previous is None else abs(previous - palm)
        release = self.previous_up.get(hand)
        available = None if release is None else (self.clock.seconds(tick) - self.clock.seconds(release)) * 1000
        self.positions.append(dict(tick=tick, hand=hand, palm_x_mm=palm, distance_mm=travel,
                                   release_tick=release, available_ms=available))
        self.previous_palm[hand] = palm
        if travel > 330 + 1e-9:
            self.error(tick, hand, "MOVE_DISTANCE", f"手掌需移动 {travel:.3f} mm，超过 330 mm",
                       "缩小跳进或改由另一只手弹奏")
        elif available is not None:
            ms = (0 if travel < 20 else 90 if travel <= 50 + 1e-9 else 140 if travel <= 100 + 1e-9
                  else 220 if travel <= 165 + 1e-9 else 320 if travel <= 250 + 1e-9 else 450)
            if len(new) >= 3:
                ms += 50
            if available < ms - 1e-7:
                self.error(tick, hand, "MOVE_TIME",
                           f"第 {release} tick 松键，手掌移动 {travel:.3f} mm，"
                           f"可用 {available:.3f} ms，至少需 {ms} ms", "提前松键、缩小跳进或减少和弦音数")

    def low_register(self, tick, stop, harmony):
        lows = [(i, n) for i, n in self.ringing.items() if n["pitch_midi"] < 48]
        pitches = sorted({n["pitch_midi"] for _, n in lows})
        conflicts = {}
        if len({p % 12 for p in pitches}) >= 3:
            conflicts["LOW_CLUSTER", ()] = f"低音区同时响起 {pitches}"
        for p, q in combinations(pitches, 2):
            if (q - p) % 12 == 0:
                continue
            if p < 36:
                conflicts["SUB_BASS", (p, q)] = f"低于 C2 的 {p} 与 {q} 叠响"
            if q - p < 7:
                conflicts["LOW_INTERVAL", (p, q)] = f"低音 {p} 和 {q} 只隔 {q-p} 半音"
        for (i, a), (j, b) in combinations(lows, 2):
            if i in self.down or a["on_tick"] >= b["on_tick"]:
                continue
            p, q = a["pitch_midi"], b["pitch_midi"]
            unknown = harmony[i] is None and harmony[j] is None
            if (p - q) % 12 and (harmony[i] != harmony[j] or
                                 (unknown and a.get("role") == b.get("role") == "bass")):
                conflicts["BASS_BLEED", (p, q)] = f"踏板保留旧低音 {p}，覆盖新低音 {q}"
        for key in self.mud.keys() - conflicts.keys():
            del self.mud[key]
        for key, detail in conflicts.items():
            start = self.mud.setdefault(key, tick)
            if start is None:
                continue
            length = (self.clock.seconds(stop) - self.clock.seconds(start)) * 1000
            if key[0] == "SUB_BASS" or length > 100 + 1e-7:
                hands = {n["hand"] for _, n in lows if not key[1] or n["pitch_midi"] in key[1]}
                self.error(start, next(iter(hands)) if len(hands) == 1 else "both", key[0],
                           f"{detail}，截至 {stop} tick 已持续 {length:.3f} ms",
                           "缩短踏板或先松开旧低音，必要时移高内声")
                self.mud[key] = None

    def pedal_windows(self, chords, changes, strikes):
        cc_ticks = [t for t, _ in changes]
        for old, new in zip(chords, chords[1:]):
            t = new["start_tick"]
            if (old["end_tick"] != t or _identity(old) == _identity(new)
                    or not strikes.get(t) or new.get("rest")
                    or new.get("sounding_name") in ("N.C.", "N.C", "NC")):
                continue
            k = bisect_right(cc_ticks, t)
            if not k or not changes[k-1][1] or cc_ticks[k-1] == t:
                continue
            if k == len(changes):
                continue  # The final pedal check reports the missing release.
            up = cc_ticks[k]
            d1 = (self.clock.seconds(up) - self.clock.seconds(t)) * 1000
            if not 20 - 1e-7 <= d1 <= 50 + 1e-7:
                self.error(t, "pedal", "PEDAL_CHANGE", f"换和弦后 {d1:.3f} ms 抬踏板",
                           "在新和弦落键后 20 至 50 ms 抬起旧踏板")
            if k + 1 >= len(changes):
                continue
            down = cc_ticks[k + 1]
            d2 = (self.clock.seconds(down) - self.clock.seconds(up)) * 1000
            if d2 > 100:
                continue  # Separate dry passage and new pedal.
            if not (20 - 1e-7 <= d2 <= 40 + 1e-7 and 40 - 1e-7 <= d1 + d2 <= 80 + 1e-7):
                self.error(down, "pedal", "PEDAL_RETAKE", f"抬起后 {d2:.3f} ms 重踩，总计 {d1+d2:.3f} ms",
                           "把重踩延迟调到 20 至 40 ms，总时长控制在 40 至 80 ms")
            if any(self.notes[i]["key_up_tick"] <= down for i in strikes[t]):
                self.error(down, "pedal", "PEDAL_MISS", "重踩前新和弦已经松键", "延长实按时间或省去这次踏板")


def validate_playability(notes, clock, *, pedal=(), profile=DEFAULT_PROFILE, gate=None,
                         chords=(), rest_intervals=(), actual_measure_timeline=None, allow_crossing=False):
    """Replay raw, unsorted note rows. Return diagnostics and independently derived positions and tails."""
    bars = actual_measure_timeline
    if bars is None:
        bars = getattr(clock, "actual_measure_timeline", None) or getattr(clock, "project", {}).get(
            "timing", {}).get("measure_timeline", [])
    audit = _Replay(clock, profile, bars, allow_crossing)
    audit.notes = list(notes)
    strikes, releases, controls = defaultdict(list), defaultdict(list), {}
    chords = sorted(chords, key=lambda c: c["start_tick"])
    starts = [c["start_tick"] for c in chords]
    harmony = {}
    for i, n in enumerate(audit.notes):
        if not audit.read_note(i, n):
            continue
        start = n["on_tick"]
        strikes[start].append(i)
        releases[n["key_up_tick"]].append(i)
        pos = bisect_right(starts, start) - 1
        harmony[i] = (_identity(chords[pos]) if pos >= 0 and start < chords[pos]["end_tick"]
                      else n.get("chord_id"))

    last = -1
    for event in pedal:
        tick, value = event.get("tick"), event.get("value")
        if (type(tick) is not int or tick <= last or not 0 <= tick <= clock.total_ticks
                or event.get("control", 64) != 64 or type(value) is not int or not 0 <= value <= 127):
            audit.error(tick if type(tick) is int else 0, "pedal", "PEDAL_EVENT", "踏板时刻、控制号或数值无效",
                        "按拍位递增排列每次 CC64 开关")
            continue
        controls[tick] = value
        last = tick
    intervals = defaultdict(list)
    for kind, rows in (("rest", [*rest_intervals, *(gate or {}).get("rest_intervals", ())]),
                       ("ring", (gate or {}).get("ringout_intervals", ())),
                       ("nc", [c for c in chords if c.get("sounding_name") in ("N.C.", "N.C", "NC")]),
                       ("rest", [c for c in chords if c.get("rest")])):
        for row in rows:
            a, b = max(0, row["start_tick"]), min(clock.total_ticks, row["end_tick"])
            if a < b:
                intervals[a].append((kind, 1))
                intervals[b].append((kind, -1))
    points = sorted({0, clock.total_ticks, *strikes, *releases, *controls, *intervals})
    active = defaultdict(int)
    changes = []
    for k, tick in enumerate(points):
        if tick in controls:
            before = audit.pedal
            audit.cc(tick, controls[tick])
            if audit.pedal != before:
                changes.append((tick, audit.pedal))
        for i in releases.get(tick, ()):
            audit.release(tick, i)
        for kind, delta in intervals.get(tick, ()):
            active[kind] += delta
        incoming = defaultdict(list)
        for i in strikes.get(tick, ()):
            n = audit.notes[i]
            audit.strike(tick, i, n)
            incoming[n["hand"]].append(i)
            if active["ring"]:
                audit.error(tick, n["hand"], "RINGOUT_ATTACK", f"只准延音的区间新增键号 {n['pitch_midi']}",
                            "移除新起音，保留已有余音")
        for hand, ids in incoming.items():
            audit.hand_position(tick, hand, ids)
        if (tick in intervals or tick in controls) and audit.pedal and (active["rest"] or active["nc"]):
            audit.error(tick, "pedal", "PEDAL_REST" if active["rest"] else "PEDAL_NC",
                        "踏板跨入休止或无和弦区间", "在区间起点抬起踏板")
        if active["rest"] and audit.ringing and (tick in intervals or incoming):
            for n in audit.ringing.values():
                audit.error(tick, n["hand"], "REST_SOUND", f"休止区间仍有键号 {n['pitch_midi']} 发声",
                            "在休止开始前松键并抬踏板")
        if k + 1 < len(points):
            audit.low_register(tick, points[k + 1], harmony)
    if audit.pedal:
        audit.error(clock.total_ticks, "pedal", "PEDAL_END", "曲终踏板仍踩下", "曲终发送 CC64 值 0")
    audit.pedal_windows(chords, changes, strikes)
    spans = [dict(n, on_sec=clock.seconds(n["on_tick"]), key_up_sec=clock.seconds(n["key_up_tick"]),
                  sound_end_tick=audit.ends.get(i, clock.total_ticks),
                  sound_end_sec=clock.seconds(audit.ends.get(i, clock.total_ticks)))
             for i, n in enumerate(audit.notes) if i in harmony]
    return dict(valid=not audit.errors, errors=sorted(audit.errors, key=lambda e: e["tick"]),
                hand_positions=audit.positions, sounding_spans=spans)
