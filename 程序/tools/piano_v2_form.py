"""全曲织体规划。短间奏和变拍保留实际时间，不单独消耗主织体切换次数。"""
from collections import Counter
from math import pi, sin
from statistics import median

from piano_v2_patterns import GRID, adapt_pattern, for_meter, load_patterns, meter_name


def _unit(value):
    return max(0., min(1., value))


def main_vocals(source):
    return sorted((n for n in source.accepted_vocal_project["events"]
                   if n.get("pitch_midi") is not None and n.get("role", "main") == "main"
                   and not n.get("grace") and "stop" not in n.get("ties", ())),
                  key=lambda n: n["start_tick"])


def _overlap(row, a, z):
    return max(0, min(z, row["end_tick"]) - max(a, row["start_tick"]))


def _features(source):
    shared = source.shared_analysis
    phrases = shared.get("phrase_harmony_plan", {}).get("phrases", [])
    vocals = main_vocals(source)
    windows = shared.get("harmony_windows", [])
    rms = ("accompaniment_rms", "harmonic_rms", "drum_rms", "drum_ratio")
    bars = []
    for bar in source.actual_measure_timeline:
        a, z = bar["start_tick"], bar["end_tick"]
        n, d = map(int, meter_name(bar["meter"]).split("/"))
        span = z - a
        inst = sum(_overlap(s, a, z) for s in source.sections)
        full = not inst and not bar.get("pickup") and span == GRID * 16 * n // d
        # 录音分析和实印路线可能使用不同的小节线，按时间交集取平均。
        weights = [(w, _overlap(w, a, z)) for w in windows if w["start_tick"] < z and w["end_tick"] > a]
        total = sum(length for _, length in weights) or 1
        level = {k: round(sum(w.get(k, 0.) * l for w, l in weights) / total, 6) for k in rms}
        texture = max(shared.get("measure_textures", []), key=lambda r: _overlap(r, a, z), default=None)
        if not texture or not _overlap(texture, a, z):
            texture = {}
        phrase = max(phrases, key=lambda r: _overlap(r, a, z), default=None)
        if not phrase or not _overlap(phrase, a, z):
            phrase = {}
        segment = max(shared.get("sections", []), key=lambda r: _overlap(r, a, z), default={})
        sung = [v for v in vocals if a <= v["start_tick"] < z]
        sounding = [v for v in vocals if v["start_tick"] < z and v["start_tick"] + v["duration_ticks"] > a]
        density = sum(bool(v.get("lyric") or v.get("lyric_index") is not None) for v in sung) * 480 / span
        pitch = median([v["pitch_midi"] for v in sounding] or [0])
        high = sum(min(z, v["start_tick"] + v["duration_ticks"]) - max(a, v["start_tick"])
                   for v in sounding if v["pitch_midi"] >= 72)
        ticks = set(texture.get("attack_grid_ticks", ()))
        duration = source.clock.seconds(z) - source.clock.seconds(a)
        bars.append(dict(measure=bar["number"], start_tick=a, end_tick=z, meter=meter_name(bar["meter"]),
                         bpm=round(span / 8 / duration, 3), full=full, vocal_ticks=max(0, span - inst),
                         section=segment.get("kind", "vocal"), family=phrase.get("family_id"),
                         phrase=phrase.get("id"), texture=texture.get("kind"),
                         sync=bool(840 in ticks and 960 not in ticks),
                         sixteenths=sum(t % 240 == 120 for t in ticks), vocal_pitch=pitch,
                         lyric_density=round(density, 3), thin=bool(density >= 1.75 or high >= span * .45),
                         **level))
    return bars


def _groups(bars):
    # 乐句边界优先。间奏跨过后继续累计完整的演唱小节。
    group = []
    full = 0
    for b in bars:
        if b["vocal_ticks"] < GRID:
            continue
        if full >= 4 and (full >= 6 or not b["phrase"] or b["phrase"] != group[-1]["phrase"]):
            yield group
            group, full = [], 0
        group.append(b)
        full += int(b["full"])
    if group:
        yield group


def _describe(groups):
    def mid(rows, key):
        return median([b[key] for b in rows if key != "vocal_pitch" or b[key]] or [0])

    result = []
    for group in groups:
        full = [b for b in group if b["full"]]
        rows = full or group
        families = Counter(b["family"] for b in rows if b["family"])
        result.append(dict(measures=[b["measure"] for b in group], full_bars=len(full),
                           family=families.most_common(1)[0][0] if families else None,
                           block_share=sum(b["texture"] == "block" for b in rows) / len(rows),
                           sync=sum(b["sync"] for b in rows) / len(rows),
                           flow=median(b["sixteenths"] for b in rows),
                           **{k: mid(rows, k) for k in ("accompaniment_rms", "harmonic_rms", "drum_rms",
                                                       "drum_ratio", "vocal_pitch", "lyric_density")}))
    if not result:
        return result
    opening = result[:max(1, min(2, len(result) // 3))]
    base = mid(opening, "vocal_pitch")
    seen = Counter()
    for i, g in enumerate(result):
        def relative(key):
            values = [s[key] for s in result]
            return _unit((g[key] - min(values)) / max(.025, max(values) - min(values)))
        loud = .55 * relative("accompaniment_rms") + .45 * relative("harmonic_rms")
        band = min(_unit(g["drum_rms"] / .09), _unit(g["drum_ratio"] / .42))
        advance = i / max(1, len(result) - 1)
        repeat = bool(g["family"] and seen[g["family"]])
        seen[g["family"]] += 1
        lift = _unit((g["vocal_pitch"] - base) / 6) if base else 0
        drive = .42 * loud + .24 * band + .14 * lift + .06 * _unit(g["lyric_density"] / 2)
        score = _unit(drive + .095 * advance + .05 * repeat - .12 * (i == 0))
        if i == len(result) - 1 and loud < .22 and band < .35:
            score *= .65
        role = "verse"
        if i and score >= .60:
            role = "final_chorus" if advance >= .7 else "chorus"
        elif score >= .43 and (lift > .15 or (i + 1 < len(result) and
                                              result[i + 1]["accompaniment_rms"] > g["accompaniment_rms"])):
            role = "pre_chorus"
        g.update(energy=round(score, 4), band=round(band, 4), form=role, repeated=repeat)
    return result


def _cost(p, g):
    # 对持续的柱式节奏和鼓组给予较高权重，避免仅凭一记鼓声改变织体。
    target = g["energy"]
    if g["form"] in ("chorus", "final_chorus"):
        target = max(.8, target)
    band = .7 * g["band"] + .3 * g["block_share"]
    extra = {"P4_BROKEN_8": .48 * band - .12, "P4_SPARSE_PAD": .45 * band,
             "P4_SEMI_BROKEN": .32 * band - .09, "P4_STEADY_COMP": .32 - .65 * band,
             "P4_SYNC_GROOVE": .47 - .75 * band - .96 * g["sync"],
             "P4_CHORUS_DRIVE": -.18 if target >= .8 else .28,
             "P4_SLOW_FLOW_16": -.26 if g["flow"] >= 5 and band < .5 else 1.5}
    return 2.8 * abs(target - p.energy) + extra.get(p.id, 0.)


def _select(sections, patterns):
    # 每个状态保存前一主型、已练习的完整小节数、切换次数、已使用的主型集合。
    states = {(None, 0, 0, frozenset()): (0., ())}
    for g in sections:
        costs = {p.id: _cost(p, g) * max(1, g["full_bars"]) for p in patterns}
        step = {}
        for (prev, run, switches, seen), (value, path) in states.items():
            for key, cost in costs.items():
                change = prev is not None and prev != key
                used = seen | {key}
                if len(used) > 3 or (change and (switches == 3 or run < 4)):
                    continue
                count = min(4, g["full_bars"] + (0 if change else run))
                state = key, count, switches + int(change), used
                score = value + cost + 2.1 * change + .95 * (len(used) > len(seen))
                candidate = round(score, 6), path + (key,)
                if state not in step or candidate < step[state]:
                    step[state] = candidate
        states = step
    return min(v for (_, run, switches, _), v in states.items() if run == 4 or not switches)[1]


def plan_form(source):
    bars = _features(source)
    groups = list(_groups(bars))
    sections = _describe(groups)
    steady = source.accepted_vocal_project.get("timing", {}).get("steady_tempo_bpm")
    bpm = round(steady or median(b["bpm"] for b in bars), 3)
    meter = Counter(b["meter"] for b in bars).most_common(1)[0][0]
    patterns = for_meter(meter, bpm)
    path = _select(sections, patterns)
    last = path[0] if path else patterns[0].id
    for i, (key, g, rows) in enumerate(zip(path, sections, groups), 1):
        g.update(main_pattern=key, section_id=f"vocal_{i:03}")
        for j, b in enumerate(rows):
            arch = sin(pi * (j + .35) / len(rows))
            b.update(main_pattern=key, form=g["form"], energy=g["energy"], section_id=g["section_id"],
                     arch=round(arch, 4))
    for b in bars:
        if "main_pattern" not in b:
            b.update(main_pattern=last, form="instrumental", section_id=None,
                     energy=.30 if b["section"] == "outro" else .46, arch=.5)
        last = b["main_pattern"]
        main = load_patterns()[last]
        # 快速三拍按稳定速度选型。慢歌十六分还需检查实际变速后的持续手速。
        rate = max(b["bpm"], bpm) if main.id == "P4_SLOW_FLOW_16" else bpm
        b["pattern_id"] = adapt_pattern(main, b["meter"], rate).id
    return dict(bpm=bpm, primary_meter=meter, main_patterns=list(dict.fromkeys(path)) or [last],
                macro_switches=sum(a != b for a, b in zip(path, path[1:])), sections=sections,
                bar_assignments=bars)


def velocities(bar, count, *, bass=False, strong=False, melody=False, accent=False, sweep=None):
    """从低到高返回同次起音的力度。和弦高声部统一比内声高 10 或 12。"""
    chorus = bar["form"] in ("chorus", "final_chorus")
    intensity = _unit(bar["energy"] + .17 * (bar["arch"] - .5) + (.09 if strong else -.06))
    if melody:
        return [round(82 + 18 * intensity) if accent else round(68 + 24 * intensity)]
    if bass:
        low, high = (60, 80) if chorus else (48, 65)
        return [round(low + (high - low) * intensity)]
    if sweep:
        top = (76 if strong else 70) if sweep == "down" else 56
    elif chorus and strong and bar["form"] == "final_chorus" and intensity >= .84:
        top = 82 + round(10 * (intensity - .84) / .16)
    else:
        low, high = (58, 80) if chorus else (48, 68)
        top = round(low + (high - low) * intensity)
        if bar["thin"]:
            top = max(low, top - 4)
    gap = 12 if strong and top >= 54 else 10
    return [top - gap] * (count - 1) + [top]
