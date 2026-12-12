"""Sounding-pitch evidence and local-key functional grammar."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from math import log

import numpy as np

from accompaniment_analysis import PITCH_NAMES_FLAT, PITCH_NAMES_SHARP


QUALITIES = ("", "m", "sus4", "m7b5")
ROOTS = np.repeat(np.arange(12), len(QUALITIES))
EPS = 1e-6


def pitch_name(pc, tonic_pc, mode):
    relative_major = (tonic_pc + (3 if mode == "minor" else 0)) % 12
    names = PITCH_NAMES_FLAT if relative_major in (1, 3, 5, 8, 10) else PITCH_NAMES_SHARP
    return names[pc % 12]


@dataclass(frozen=True)
class State:
    root_pc: int
    quality: str
    degree: str
    function: str
    target: str | None
    sounding_name: str


@dataclass(frozen=True)
class KeyModel:
    states: tuple[State, ...]
    prior: np.ndarray
    transition: np.ndarray


# (root distance, quality): (degree, functional group, primary resolution).
_MAJOR_CORE = {
    (0, ""): ("I", "T", None), (2, "m"): ("ii", "S", "V"),
    (4, "m"): ("iii", "T", None), (5, ""): ("IV", "S", None),
    (7, ""): ("V", "D", "I"), (9, "m"): ("vi", "T", None),
}
_MAJOR_COLOR = {
    (2, ""): ("V/V", "D", "V"), (4, ""): ("V/vi", "D", "vi"),
    (11, "m7b5"): ("iiø7/vi", "S", "V/vi"), (9, ""): ("V/ii", "D", "ii"),
    (7, "m"): ("v/ii", "S", "V/ii"), (5, "m"): ("iv", "S", "I"),
    (8, ""): ("bVI", "S", "bVII"), (10, ""): ("bVII", "S", None),
}
_MINOR_CORE = {
    (0, "m"): ("i", "T", None), (3, ""): ("bIII", "T", None),
    (5, "m"): ("iv", "S", None), (7, "m"): ("v", "D", "i"),
    (7, ""): ("V", "D", "i"), (8, ""): ("bVI", "S", None),
    (10, ""): ("bVII", "D", None),
}
_MINOR_COLOR = {
    (0, ""): ("V/iv", "D", "iv"), (2, ""): ("V/V", "D", "V"),
    (2, "m7b5"): ("iiø7", "S", "V"),
    (5, ""): ("IV", "S", None),
}
POP_PROGRESSIONS = (
    ("I", "V", "vi", "iii", "IV", "I"), ("IV", "V", "iii", "vi", "ii", "V", "I"),
    ("I", "vi", "IV", "V"), ("vi", "IV", "I", "V"), ("I", "iii"), ("I", "IV"),
    ("IV", "iii"), ("bIII", "iv"), ("IV", "iv", "V"), ("bVI", "bVII", "I"),
    ("bVII", "V"), ("i", "iv", "V", "i"), ("i", "bVI", "bIII", "bVII", "i"),
    ("vi", "V", "IV", "iii", "ii"), ("vi", "Vsus4"), ("iii", "V/ii", "ii"),
    ("vi", "V/V", "V"), ("IV", "V/V", "Vsus4"), ("I", "V/V"), ("I", "V/vi", "vi"),
    ("ii", "iv", "I"), ("vi", "iv"), ("ii", "Vsus4", "V"), ("IV", "Vsus4", "I"),
    ("I", "Vsus4", "vi"),
)
_PREFERRED_PAIRS = {pair for path in POP_PROGRESSIONS for pair in zip(path, path[1:])}
_ROMAN = ("I", "bII", "II", "bIII", "III", "IV", "#IV", "V", "bVI", "VI", "bVII", "VII")


@lru_cache(maxsize=24)
def key_model(tonic_pc, mode):
    """State IDs are absolute pitch class * len(QUALITIES) + quality index."""
    core, color = (_MINOR_CORE, _MINOR_COLOR) if mode == "minor" else (_MAJOR_CORE, _MAJOR_COLOR)
    states, prior = [], []
    for root in range(12):
        distance = (root - tonic_pc) % 12
        for quality in QUALITIES:
            chord = distance, quality
            if chord in core:
                info, cost = core[chord], 0.
            elif chord in color:
                info = color[chord]
                cost = .42 if info[0] == "iiø7/vi" else .24
            elif quality == "sus4" and distance == 7:
                info, cost = ("Vsus4", "D", "V"), (.24 if mode == "minor" else .22)
            else:
                degree = _ROMAN[distance]
                if quality == "sus4":
                    degree += "sus4"
                elif quality:
                    degree = degree.lower() + ("ø7" if quality == "m7b5" else "")
                info, cost = (degree, "chromatic", None), (1.5 if quality == "m7b5" else 1.)
            states.append(State(root, quality, *info, pitch_name(root, tonic_pc, mode) + quality))
            prior.append(-cost)

    transition = np.empty((len(states), len(states)))
    for i, src in enumerate(states):
        for j, dst in enumerate(states):
            if i == j:
                value = 0.
            elif src.degree == "iiø7/vi":
                value = {"V/vi": .30, "vi": .05}.get(dst.degree, -.45)
            elif src.target == dst.degree:
                value = .26
            elif (src.degree, dst.degree) in _PREFERRED_PAIRS:
                value = .14
            elif src.function == "D" and dst.function == "S":
                value = -.22
            elif src.root_pc == dst.root_pc or "chromatic" in (src.function, dst.function):
                value = -.20
            elif (src.function, dst.function) in {("S", "D"), ("D", "T"), ("T", "S")}:
                value = .06
            else:
                value = -.04
            transition[i, j] = value
    prior = np.array(prior)
    prior.flags.writeable = transition.flags.writeable = False
    return KeyModel(tuple(states), prior, transition)


def _chord_templates():
    weights = {
        "": {0: 1.15, 4: 1.05, 7: .75, 3: -.55},
        "m": {0: 1.15, 3: 1.05, 7: .75, 4: -.55},
        "sus4": {0: 1., 5: .88, 7: .72, 3: -.55, 4: -.55, 9: -.38},
        "m7b5": {0: .80, 3: .78, 6: .72, 10: .48, 4: -.55, 7: -.55},
    }
    templates = np.zeros((len(ROOTS), 12))
    for i, root in enumerate(ROOTS):
        for interval, weight in weights[QUALITIES[i % len(QUALITIES)]].items():
            templates[i, (root + interval) % 12] = weight
    return templates


_CHORD_TEMPLATES = _chord_templates()


@dataclass(frozen=True)
class AcousticEvidence:
    start_ticks: np.ndarray
    end_ticks: np.ndarray
    rms: np.ndarray
    active: np.ndarray
    chroma: np.ndarray
    bass: np.ndarray
    bass_pc: np.ndarray
    confidence: np.ndarray
    scores: np.ndarray


def _normalise(rows):
    totals = rows.sum(axis=1, keepdims=True)
    return np.divide(rows, totals, out=np.zeros_like(rows), where=totals > EPS)


def _concentration(rows):
    # 小节置信度参与定稿摘要。Linux 的向量对数与 Windows 标量对数
    # 有末位差异，重放时须与打印时使用同一种计算路径。
    values = np.maximum(rows, 1e-15)
    logs = np.fromiter(map(log, values.flat), dtype=float, count=values.size).reshape(rows.shape)
    entropy = -(rows * logs).sum(axis=1)
    return np.where(rows.sum(axis=1) > EPS, np.clip(1 - entropy / log(12), 0, 1), 0.)


def acoustic_evidence(project):
    """Re-score raw observations once per song, without notation, melody or legacy scores."""
    windows = sorted(project.get("shared_analysis", project).get("harmony_windows", []),
                     key=lambda window: window["start_tick"])
    start = np.array([w["start_tick"] for w in windows], dtype=int)
    end = np.array([w["end_tick"] for w in windows], dtype=int)
    rms = np.array([max(0., w["harmonic_rms"] if "harmonic_rms" in w else w.get("accompaniment_rms", 0.))
                    for w in windows])
    median = float(np.median(rms[rms > 0])) if np.any(rms > 0) else 0.
    floor = max(EPS, .025 * median)
    active = (rms > floor) & (end > start)

    def distribution(field):
        zeros = (0.,) * 12
        rows = []
        for window in windows:
            row = window.get(field)
            if row is None or len(row) == 0:
                row = zeros
            if len(row) != 12:
                raise ValueError(f"{field} at tick {window['start_tick']} needs 12 pitch classes")
            rows.append(row)
        values = np.asarray(rows, dtype=float).reshape(-1, 12)
        return _normalise(np.maximum(0., values))

    chroma = _normalise(.7 * distribution("decoding_chroma") + .3 * distribution("harmonic_mid_chroma"))
    bass = distribution("bass_chroma")
    has_bass = bass.sum(axis=1) > EPS
    bass_pc = np.full(len(windows), -1)
    bass_pc[has_bass] = bass[has_bass].argmax(axis=1)
    # A bassless window contributes exactly zero to every root's bass score.
    support = bass[:, ROOTS].copy()
    inversions = {"": ((4, .62), (7, .38), (10, .30)),
                  "m": ((3, .32), (7, .35), (10, .56)), "sus4": ((7, .38),)}
    for quality, intervals in inversions.items():
        columns = slice(QUALITIES.index(quality), None, len(QUALITIES))
        for interval, weight in intervals:
            np.maximum(support[:, columns], weight * np.roll(bass, -interval, axis=1),
                       out=support[:, columns])
    scores = 3.8 * (chroma @ _CHORD_TEMPLATES.T) + 1.65 * support
    best = np.partition(scores, -2, axis=1)[:, -2:]
    margin = np.minimum(1., (best[:, 1] - best[:, 0]) / .65)
    energy = np.clip((rms - floor) / max(.25 * median, EPS), 0., 1.)
    concentration = _concentration(chroma)
    bass_concentration = _concentration(bass)
    available = (chroma.sum(axis=1) > EPS) | has_bass
    confidence = energy * (.22 + .40 * concentration + .23 * bass_concentration + .15 * margin)
    confidence = np.where(active & available, confidence, 0.)
    return AcousticEvidence(start, end, rms, active, chroma, bass, bass_pc, confidence, scores)


_KS = np.array([
    np.roll(profile, shift)
    for profile in ((6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88),
                    (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17))
    for shift in range(12)
])
_KS -= _KS.mean(axis=1, keepdims=True)
_KS /= np.linalg.norm(_KS, axis=1, keepdims=True)


def _correlate(histogram):
    centered = histogram - histogram.mean()
    norm = np.linalg.norm(centered)
    return _KS @ centered / norm if norm > EPS else np.zeros(24)


def main_vocal_note(note):
    return (note.get("pitch_midi") is not None and not note.get("grace")
            and not note.get("collapsed_to_grace")
            and note.get("role") not in {"grace", "ornament", "turn"})


def _key_identity(key):
    if isinstance(key, str):
        tonic, _, mode = key.partition(":")
        key = {"tonic": tonic, "mode": mode or "major"}
    mode = key.get("mode", "major")
    pc = key.get("tonic_pc")
    if pc is None:
        tonic = key["tonic"].replace("♭", "b").replace("♯", "#")
        base = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}[tonic[0].upper()]
        pc = (base + tonic[1:].count("#") - tonic[1:].count("b")) % 12
    return int(pc) + (12 if mode == "minor" else 0)


def _key_name(index):
    mode = "major" if index < 12 else "minor"
    return pitch_name(index % 12, index % 12, mode) + ":" + mode


def infer_harmonic_key_segments(project, bars, *, evidence=None):
    """Score all 24 sounding keys independently within each accepted notation segment."""
    if not bars:
        return []
    e = evidence if evidence is not None else acoustic_evidence(project)
    vocal = project.get("accepted_vocal_project", project)
    notation = vocal.get("notation", {})
    start, end = bars[0]["start_tick"], bars[-1]["end_tick"]
    changes = {start: _key_identity(notation.get("key", {"tonic_pc": 0}))}
    measure_starts = {bar.get("play_measure", i): bar["start_tick"] for i, bar in enumerate(bars, 1)}
    for segment in notation.get("key_segments", vocal.get("key_segments", [])):
        tick = segment.get("start_tick")
        if tick is None:
            tick = measure_starts[int(segment.get("start_measure", 1))]
        tick = max(start, int(tick))
        if tick < end:
            changes[tick] = _key_identity(segment["key"])
    ticks = sorted(changes) + [end]
    notes = sorted((n for n in vocal.get("quantized_notes", []) if main_vocal_note(n)),
                   key=lambda n: n["start_tick"])
    # An actual break or the last note of a sung line increases cadential weight.
    entries = []
    for i, note in enumerate(notes):
        on = note["start_tick"]
        off = note.get("end_tick", on + note.get("duration_ticks", 0))
        after = notes[i + 1] if i + 1 < len(notes) else None
        phrase_end = (after is None or after.get("line_index") != note.get("line_index")
                      or after["start_tick"] - off >= 240)
        weight = (1.5 if phrase_end else 1.) * (1.3 if off - on >= 480 else 1.)
        entries.append((on, off, int(note["pitch_midi"]) % 12, weight))
    downbeats = np.isin(e.start_ticks, [b["start_tick"] for b in bars])
    result = []
    for a, b in zip(ticks, ticks[1:]):
        durations = np.maximum(0, np.minimum(e.end_ticks, b) - np.maximum(e.start_ticks, a)) * e.active
        chroma = durations @ e.chroma
        bass = (durations * (1. + .35 * downbeats)) @ e.bass
        voice = np.zeros(12)
        for on, off, pc, weight in entries:
            voice[pc] += weight * max(0, min(off, b) - max(on, a))
        histograms = (chroma, bass, voice)
        channels = np.array([_correlate(h) for h in histograms])
        weights = np.array([.55, .25, .20]) * [np.ptp(h) > EPS for h in histograms]
        if weights.sum() > 0:
            weights /= weights.sum()
        combined = weights @ channels
        original, best = changes[a], int(combined.argmax())
        gain = float(combined[best] - combined[original])
        # Short, unaccompanied or conflicting passages retain the notation key.
        acoustic_agreement = (weights[:2] > 0) & (channels[:2, best] > channels[:2, original])
        switch = (gain >= .075 and combined[best] >= .40 and durations.sum() >= 960
                  and acoustic_agreement.any())
        selected = best if switch else original
        mode = "major" if selected < 12 else "minor"
        result.append({
            "start_tick": int(a), "end_tick": int(b), "tonic_pc": selected % 12, "mode": mode,
            "original_tonic_pc": original % 12, "original_mode": "major" if original < 12 else "minor",
            "tonic_name": _key_name(selected).split(":")[0],
            "original_tonic_name": _key_name(original).split(":")[0],
            "original_key": _key_name(original), "harmonic_key": _key_name(selected),
            "changed": selected != original, "original_score": float(combined[original]),
            "selected_score": float(combined[selected]), "best_candidate": _key_name(best),
            "best_gain": gain, "channel_weights": dict(zip(("chroma", "bass", "vocal"), weights.tolist())),
            "candidates": [{"key": _key_name(int(k)), "score": float(combined[k]),
                            "chroma": float(channels[0, k]), "bass": float(channels[1, k]),
                            "vocal": float(channels[2, k])} for k in np.argsort(-combined, kind="stable")],
        })
    return result
