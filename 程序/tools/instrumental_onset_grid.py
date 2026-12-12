"""Locate a writable sixteenth on the existing measure and gate boundaries."""
from bisect import bisect_right
from math import ceil, floor


def nearest_onset_slot(clock, seconds, bars, gate, starts=None):
    if not bars:
        return None
    raw = clock.tick(seconds)
    if starts is None:
        starts = [bar["start_tick"] for bar in bars]
    index = max(0, bisect_right(starts, raw) - 1)
    slots = []
    for bar in bars[max(index - 1, 0):index + 2]:
        start = bar["start_tick"]
        lo = max(start, gate["start_tick"])
        hi = min(bar["end_tick"], gate["end_tick"])
        first = start + ceil((lo - start) / 120) * 120
        last = start + floor((hi - 1 - start) / 120) * 120
        if first <= last:
            slots.append(min(last, max(first, start + round((raw - start) / 120) * 120)))
    return min(slots, key=lambda tick: (abs(tick - raw), tick), default=None)
