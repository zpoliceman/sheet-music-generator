"""Recognise sung phrases whose printed guitar can use the first performance."""

from collections import defaultdict
from difflib import SequenceMatcher
from functools import lru_cache
from math import ceil
import re


FIRST_PASS_POLICY = "first_guitar_performance_over_a_matching_sung_phrase_v1"


def chord_family(quality):
    # Sevenths and added ninths retain the underlying major/minor chord.
    return {"maj7": "", "7": "", "add9": "", "m7": "m", "madd9": "m"}.get(
        quality, quality
    )


def segments(events, start, end, extract):
    result = []
    for event in events:
        if event["end_tick"] <= start or event["start_tick"] >= end:
            continue
        value = extract(event)
        if not result or result[-1][1] != value:
            result.append((max(0, event["start_tick"] - start), value))
    return tuple(result)


def guitar_features(project, bars):
    guitar = project["arrangements"]["guitar"]
    config = guitar.get("configuration", {})
    changes = project["shared_analysis"].get("notation", {}).get("key_segments", [])
    key_spans = [
        dict(
            start_tick=c["start_tick"],
            end_tick=(
                changes[i + 1]["start_tick"]
                if i + 1 < len(changes)
                else bars[-1]["end_tick"]
            ),
            label=c.get("key", {}).get("label"),
        )
        for i, c in enumerate(changes)
    ]
    result = []
    for bar in bars:
        t, z = bar["start_tick"], bar["end_tick"]
        notes = [
            n for n in guitar["notes"] if n["start_tick"] < z and n["end_tick"] > t
        ]
        attacks = {n["start_tick"] - t for n in notes if n["start_tick"] >= t}
        # Duration up to the next attack distinguishes held notes from clipped rests,
        # without requiring each finger or optional double-stop to release identically.
        sounding = set()
        for n in notes:
            sounding.update(
                range(
                    max(0, n["start_tick"] - t) // 60,
                    ceil(min(z - t, n["end_tick"] - t) / 60),
                )
            )
        protected = any(
            n.get("role") not in ("harmony", "bass")
            or n.get("source_melody_id")
            or n.get("melody_accent")
            or n.get("ornament")
            for n in notes
        )
        strokes = tuple(
            (e["start_tick"] - t, e.get("kind"), e.get("stroke"))
            for e in guitar.get("attack_events", [])
            if t <= e["start_tick"] < z
            and (e.get("stroke") or "strum" in str(e.get("kind")))
        )
        chords = segments(
            guitar["readable_harmony"],
            t,
            z,
            lambda h: (
                h["root_pc"],
                chord_family(h["quality"]),
                h["bass_pc"],
                h.get("key", {}).get("label"),
            ),
        )
        grips = segments(
            guitar["fingering_diagrams"],
            t,
            z,
            lambda g: (
                g.get("root_pc"),
                chord_family(g.get("quality")),
                g.get("bass_pc"),
                g.get("capo"),
            ),
        )
        capos = segments(
            config.get("capo_segments", []),
            t,
            z,
            lambda x: (x.get("capo_fret"), x.get("key")),
        )
        keys = segments(key_spans, t, z, lambda x: x["label"])
        result.append(
            (
                tuple(bar["meter"]),
                z - t,
                capos,
                keys,
                chords,
                grips,
                strokes,
                protected,
                frozenset(attacks),
                frozenset(sounding),
            )
        )
    return result


def related(a, b):
    if a[:7] != b[:7] or a[7] or b[7] or not a[4] or not a[5]:
        return False
    # A full attack grid may omit an occasional unaccented subdivision.
    left, right = a[8], b[8]
    if not left or not right or min(left) != min(right):
        return False
    beat = 1920 // a[0][1]
    if {t for t in left if t % beat == 0} != {t for t in right if t % beat == 0}:
        return False
    return len(left & right) >= 0.85 * len(left | right) and len(
        a[9] & b[9]
    ) >= 0.88 * len(a[9] | b[9])


def sung_lines(voice):
    chars, notes = defaultdict(list), defaultdict(list)
    for c in voice.get("lyrics", {}).get("characters", []):
        chars[c["line_index"]].append(c["text"])
    for n in voice.get("quantized_notes", []):
        if n.get("role") == "main" and n.get("line_index") is not None:
            notes[n["line_index"]].append(n)
    result = []
    for i, ns in notes.items():
        ns.sort(key=lambda n: n["start_tick"])
        pitches = [n["pitch_midi"] for n in ns if n.get("pitch_midi") is not None]
        contour = tuple(b - a for a, b in zip(pitches, pitches[1:]))
        text = re.sub(r"[^\w]", "", "".join(chars[i])).casefold()
        result.append(
            (ns[0]["start_tick"], max(n["end_tick"] for n in ns), text, contour, i)
        )
    return sorted(result)


def similar_candidates(project, bars, signatures=None):
    guitar = project["arrangements"]["guitar"]
    if (
        not bars
        or not guitar.get("readable_harmony")
        or not guitar.get("fingering_diagrams")
    ):
        return []
    features = guitar_features(project, bars)
    ties = {
        tick
        for tick in [b["start_tick"] for b in bars]
        if any(n["start_tick"] < tick < n["end_tick"] for n in guitar["notes"])
    }
    lines = sung_lines(project["accepted_vocal_project"])
    starts = [b["start_tick"] for b in bars]
    rowsize = project["arrangements"]["guitar"]["configuration"].get(
        "maximum_bars_per_reading_line", 4
    )
    count = len(bars)

    @lru_cache(None)
    def same_line(i, j):
        a, b = lines[i], lines[j]
        if a[2] and a[2] == b[2]:
            return True
        return (
            min(len(a[3]), len(b[3])) >= 3
            and SequenceMatcher(None, a[3], b[3], autojunk=False).ratio() >= 0.70
        )

    def phrase(a, b, k):
        t, u = starts[a], starts[b]
        z = bars[a + k - 1]["end_tick"]
        beat = 1920 // bars[a]["meter"][1]

        def inner(start):
            return [
                i
                for i, l in enumerate(lines)
                if start - 2 * beat <= l[0] < start + z - t and l[1] > start
            ]

        left, right = inner(t), inner(u)
        if min(len(left), len(right)) < 2:
            return
        matched = []
        for i in left:
            choices = [
                j
                for j in right
                if (not matched or j > matched[-1][1])
                and abs((lines[i][0] - t) - (lines[j][0] - u)) <= 1.5 * beat
                and same_line(i, j)
            ]
            if choices:
                matched.append(
                    (
                        i,
                        min(
                            choices,
                            key=lambda j: abs(lines[i][0] - t - lines[j][0] + u),
                        ),
                    )
                )
        if len(matched) < 2 or len(matched) < 0.67 * max(len(left), len(right)):
            return
        first, last = matched[0], matched[-1]
        for side, start in enumerate((t, u)):
            if abs(lines[first[side]][0] - start) > 2 * beat:
                return
            edge = start + z - t
            close = any(
                abs(lines[pair[side]][1] - edge) <= 2.5 * beat for pair in matched[-2:]
            )
            carry = (
                lines[last[side]][0] < edge < lines[last[side]][1]
                and edge - lines[last[side]][0] <= 3 * beat
            )
            if not (close or carry):
                return
        return [(lines[i][4], lines[j][4]) for i, j in matched]

    choices = []
    for lag in range(4, count):
        end = 0
        while end + lag < count:
            if not related(features[end], features[end + lag]):
                end += 1
                continue
            begin = end
            while end + lag < count and related(features[end], features[end + lag]):
                end += 1
            best = None
            for a in range(begin, end - 3):
                b = a + lag
                for k in range(min(end - a, lag), 3, -1):
                    if (
                        signatures is not None
                        and signatures[a : a + k] == signatures[b : b + k]
                    ):
                        continue
                    if any(
                        t in ties
                        for t in (
                            starts[a],
                            starts[b],
                            bars[a + k - 1]["end_tick"],
                            bars[b + k - 1]["end_tick"],
                        )
                    ):
                        continue
                    gap = lag - k
                    method = (
                        "repeat"
                        if not gap
                        else "volta" if gap <= k and b + k < count else "ds"
                    )
                    if method == "ds" and b + k == count:
                        continue
                    matched = phrase(a, b, k)
                    if not matched:
                        continue
                    rows = k / max(1, rowsize)
                    turns = max(0, ceil(lag / (rowsize * 4)) - 1)
                    gain = (
                        0.80 * rows
                        - {"repeat": 0.40, "volta": 0.65, "ds": 0.80}[method]
                        - 0.25 * turns
                    )
                    if gain <= 0:
                        continue
                    gain = round(gain + 0.025 * min(6, len(matched)), 4)
                    evidence = dict(
                        version=3,
                        policy=FIRST_PASS_POLICY,
                        valid=True,
                        variant_regions=0,
                        reading_gain=gain,
                        guitar_source="first_performance",
                        paired_lyric_lines=matched,
                        continuous_return_seconds=bars[b + k - 1]["end_seconds"]
                        - bars[b]["start_seconds"],
                    )
                    choice = dict(
                        first=a + 1,
                        second=b + 1,
                        length=k,
                        last=b + k,
                        method=method,
                        second_ending_last=b + k + 1 if method == "volta" else None,
                        reading_gain=gain,
                        phrase_reuse_assessment=evidence,
                    )
                    if best is None or (gain, k) > (
                        best["reading_gain"],
                        best["length"],
                    ):
                        best = choice
                    break
            if best:
                choices.append(best)
    return choices


def first_guitar_sources(plan):
    from guitar_repeat_variants import variant_pairs
    return {
        g["second_first"] + i: g["canonical_first"] + i
        for g in plan["repeat_groups"]
        if g["phrase_reuse_assessment"].get("guitar_source") == "first_performance"
        for i in range(g["length_bars"])
        if (g["canonical_first"]+i,g["second_first"]+i) not in variant_pairs(g)
    }
