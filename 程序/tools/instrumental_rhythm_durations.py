"""Notated right-hand actions on a projected bar, independent of string releases."""
from guitar_rhythm_beams import beat_origin, beat_ticks


def right_hand_durations(bar_start, bar_end, meter, pickup, groups):
    """Return one stem per pluck, including simultaneous plucks on several strings."""
    beat = beat_ticks(meter)
    origin = beat_origin(bar_start, bar_end, beat, pickup)
    ticks = sorted(groups)
    durations = {}
    for i, tick in enumerate(ticks):
        following = i + 1 < len(ticks)
        next_tick = ticks[i + 1] if following else bar_end
        gap = next_tick - tick
        sounding = min(note['end_tick'] - tick for note in groups[tick])
        phase = (tick - origin) % beat
        if phase or gap < beat:
            limit = min(gap, beat - phase)
            # A clipped release or an empty tail cannot justify a dotted eighth.
            values = (720, 480, 360, 240, 120) if following and gap == 360 else (720, 480, 240, 120)
            duration = next((value for value in values if value <= limit), limit)
        elif not following and sounding < beat * .75:
            duration = 120 if sounding <= 120 and (tick - origin) % 240 else 240
        elif (beat == 480 and gap >= 960 and sounding >= 720
              and (tick - origin) % 960 == 0
              and (meter[0] == 4 or tick == origin)):
            duration = 960
        elif beat == 480 and meter[0] == 4 and following and gap == 720:
            duration = 720
        else:
            duration = beat
        durations[tick] = duration
    return durations
