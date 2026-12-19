"""CC64 planning and acoustic span analysis, independent of physical fingering.

At an equal tick, a CC change applies before key release. Unreleased pedal
tails are bounded by score end for analysis. The validator rejects that state.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from itertools import combinations
from math import ceil

from accompaniment_analysis import CHORD_TYPES


def _silent(chord):
    return chord.get("rest") or chord.get("sounding_name") in ("N.C.", "N.C", "NC")


def _identity(chord):
    if "root_pc" not in chord:
        return chord.get("sounding_name", chord.get("chord_id"))
    return chord["root_pc"], chord.get("quality", ""), chord.get("bass_pc")


def _chord_tones(chord):
    root = chord.get("root_pc")
    quality = chord.get("quality", "")
    if root is None or quality not in CHORD_TYPES:
        return None
    return {(root + n) % 12 for n in CHORD_TYPES[quality]} | {chord.get("bass_pc")}


def _bands(chords, rests, total, texture):
    """Yield contiguous musical regions, splitting even a partial-bar rest."""
    bands = []
    last = 0
    for chord in sorted(chords, key=lambda c: c["start_tick"]):
        a, b = chord["start_tick"], chord["end_tick"]
        if not last <= a < b <= total:
            raise ValueError("踏板和弦区间重叠或越界")
        last = b
        if _silent(chord):
            continue
        style = chord.get("texture", texture)
        cursor = a
        for r in rests:
            x, y = r["start_tick"], r["end_tick"]
            if y <= cursor or x >= b:
                continue
            if x > cursor:
                bands.append((cursor, x, chord, style))
            cursor = max(cursor, y)
        if cursor < b:
            if (not chord.get("retake") and bands and bands[-1][1] == cursor and bands[-1][3] == style
                    and _identity(bands[-1][2]) == _identity(chord)):
                cursor = bands.pop()[0]
            bands.append((cursor, b, chord, style))
    return bands


def _window(clock, start, deadline):
    """Find a representable pair of integer ticks, including on a tempo change."""
    t = clock.seconds(start)
    # Try 30+30 ms first, then the earliest legal tick in each phase.
    # Rounding down 20 ms can otherwise reject a viable short chord.
    for delay in (.030, .020):
        up = max(round(clock.tick(t + delay)), ceil(clock.tick(t + .020) - 1e-8))
        down = max(round(clock.tick(clock.seconds(up) + delay)),
                   ceil(clock.tick(clock.seconds(up) + .020) - 1e-8))
        d1, d2 = clock.seconds(up) - t, clock.seconds(down) - clock.seconds(up)
        if (start < up < down < deadline and .020 - 1e-9 <= d1 <= .050 + 1e-9
                and .020 - 1e-9 <= d2 <= .040 + 1e-9 and d1 + d2 <= .080 + 1e-9):
            return up, down
    return None


def plan_pedal(notes, chords, clock, *, gate=None, rest_intervals=(), texture="arpeggio"):
    """Plan legato changes, staying dry for uncatchably short or dense attacks.

    Supply the realised attacks, including each bass release. An uncovered
    region is dry. A chord's texture may override the song default.
    Set retake on a new beat to clear sustained repetitions of the same harmony.
    """
    rests = sorted([*rest_intervals, *(gate or {}).get("rest_intervals", ())],
                   key=lambda r: r["start_tick"])
    bands = _bands(chords, rests, clock.total_ticks, texture)
    attacks = sorted(notes, key=lambda n: n["on_tick"])
    ticks = [n["on_tick"] for n in attacks]
    result = []

    def emit(t, value):
        result.append(dict(tick=t, control=64, value=value))

    pending_end, caught_basses = None, set()
    for a, b, chord, style in bands:
        group = attacks[bisect_left(ticks, a):bisect_left(ticks, b)]
        if not group:
            continue
        first = group[0]["on_tick"]
        if pending_end is not None and pending_end != first:
            emit(pending_end, 0)
            pending_end = None
        end = b
        if style in ("fast", "syncopated", "rock"):
            end = min(end, round(clock.tick(clock.seconds(first) + .155)))
        elif style in ("block", "chordal"):
            # Keep block chords legato at a change, but clear a long silence.
            last_key = max(n["key_up_tick"] for n in group)
            if clock.seconds(b) - clock.seconds(last_key) > .4:
                end = min(end, round(clock.tick(clock.seconds(last_key) + .120)))

        tones = _chord_tones(chord)
        passing = sorted({n["on_tick"] for n in group if n.get("non_chord_tone")
                          or (tones and n["pitch_midi"] % 12 not in tones)})
        for x, y in zip(passing, passing[1:]):
            if clock.seconds(y) - clock.seconds(x) <= .36:
                end = min(end, x)
                break

        # Clear before a new low attack if keeping the old bass would
        # conflict even during the ordinary 20-50 ms release delay.
        lows = [n for n in group if n["pitch_midi"] < 48]
        collected = set()
        for low in lows:
            p = low["pitch_midi"]
            if (len({q % 12 for q in collected | {p}}) >= 3 or
                    any((q - p) % 12 and (min(p, q) < 36 or abs(p - q) < 7) for q in collected)):
                end = min(end, low["on_tick"])
                break
            collected.add(p)

        deadline = min([end] + [n["key_up_tick"] for n in group if n["on_tick"] == first])
        window = _window(clock, first, deadline)
        if pending_end is not None:
            clear = window[0] if window else first
            # Include the previous chord's first bass, which was struck
            # BEFORE the pedal went down. Below C2 there is no overlap grace.
            if any(min(p, n["pitch_midi"]) < 36 and (p - n["pitch_midi"]) % 12
                   for p in caught_basses for n in lows if n["on_tick"] < clear):
                clear = first
            emit(clear, 0)
            pending_end = None
        if window:
            emit(window[1], 127)
            pending_end = end
            caught_basses = {n["pitch_midi"] for n in lows
                             if n["key_up_tick"] >= window[1] and n["on_tick"] < end}
    if pending_end is not None:
        emit(pending_end, 0)
    return result


def simulate_sounding_spans(notes, pedal, clock):
    """Derive [on_sec, sound_end_sec) from key releases and CC64 only."""
    times, states = [], []
    down = False
    previous_tick = -1
    for event in pedal:
        tick, value = event["tick"], event["value"]
        if (type(value) is not int or type(tick) is not int
                or event.get("control", 64) != 64 or not 0 <= value <= 127
                or not 0 <= tick <= clock.total_ticks or tick <= previous_tick):
            raise ValueError("延音踏板事件无效")
        previous_tick = tick
        if (value >= 64) != down:
            down = not down
            times.append(tick)
            states.append(down)
    spans = []
    for n in notes:
        start, up = n["on_tick"], n["key_up_tick"]
        pos = bisect_right(times, up)
        end = up
        if pos and states[pos - 1]:
            end = times[pos] if pos < len(times) else clock.total_ticks
        spans.append(dict(n, on_sec=clock.seconds(start), key_up_sec=clock.seconds(up),
                          sound_end_tick=end, sound_end_sec=clock.seconds(end)))
    return spans


def check_bass_mud(spans, chords=()):
    """Report continuous low-register conflicts. Spans use absolute seconds."""
    changes = defaultdict(list)
    for i, n in enumerate(spans):
        if n["pitch_midi"] < 48:
            changes[n["on_sec"]].append((i, True))
            changes[n["sound_end_sec"]].append((i, False))
            changes.setdefault(n["key_up_sec"], [])
    harmonic = sorted((c for c in chords if not _silent(c)), key=lambda c: c["start_tick"])
    starts = [c["start_tick"] for c in harmonic]

    def harmony(n):
        i = bisect_right(starts, n["on_tick"]) - 1
        if i >= 0 and n["on_tick"] < harmonic[i]["end_tick"]:
            return _identity(harmonic[i])
        return n.get("chord_id")

    live, issues, began = {}, [], {}
    points = sorted(changes)
    for t, stop in zip(points, points[1:]):
        for i, on in changes[t]:
            if on:
                live[i] = spans[i]
            else:
                live.pop(i)
        pitches = sorted({n["pitch_midi"] for n in live.values()})
        active = set()
        if len({p % 12 for p in pitches}) >= 3:
            active.add(("LOW_CLUSTER", ()))
        for p, q in combinations(pitches, 2):
            if (q - p) % 12:
                if p < 36:
                    active.add(("SUB_BASS", (p, q)))
                if q - p < 7:
                    active.add(("LOW_INTERVAL", (p, q)))
        for old, new in combinations(sorted(live.values(), key=lambda n: n["on_tick"]), 2):
            p, q = old["pitch_midi"], new["pitch_midi"]
            first, second = harmony(old), harmony(new)
            changed = (first != second if first is not None or second is not None
                       else old.get("role") == new.get("role") == "bass")
            if (old["on_tick"] < new["on_tick"] and (p - q) % 12 and
                    old["key_up_sec"] <= t and changed):
                active.add(("BASS_BLEED", (p, q)))
        for key in began.keys() - active:
            del began[key]
        for key in sorted(active):
            start = began.setdefault(key, t)
            if start is not None and (key[0] == "SUB_BASS" or stop - start > .100 + 1e-10):
                issues.append(dict(code=key[0], pitches=key[1] or tuple(pitches), seconds=start,
                                   through_sec=stop))
                began[key] = None
    return issues
