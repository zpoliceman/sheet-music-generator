"""Content-addressed model observations and acoustically grounded note events."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from functools import lru_cache
import gzip
import hashlib
from io import BytesIO
import json
import math
from pathlib import Path
import zlib

import numpy as np
from scipy.fft import rfft
from scipy.signal import find_peaks, resample_poly, stft
import soundfile as sf

from instrumental_entry_gate import checked_path, digest_file
from instrumental_source_melody import MODEL_REL, ROOT, fingerprint


CACHE_DIR = ROOT / "data" / "polyphonic_v3_cache"
SCHEMA_VERSION = 1
MODEL_ID = "yourmt3_yptf_moe_multi_nops"
CKPT_SHA256 = "ae38e415c79efd5592dcb9b658cdb99ddb11d4c4e1eaa364cab04a052473fc25"
VIEWS = ("other_mid", "acc_mid", "other_soft_l", "other_soft_r")
SOFT_CROSS_CANCEL = 0.25
MELODIC_FAMILIES = {"piano", "guitar", "wind_brass", "synth_lead", "chromatic_percussion", "other"}
PAD_FAMILIES = {"synth_pad", "strings_ensemble", "organ"}
NON_PITCHED_FAMILIES = {"drums", "unpitched_percussion", "sound_effects"}
FAMILIES = MELODIC_FAMILIES | PAD_FAMILIES | NON_PITCHED_FAMILIES | {"bass"}
FFT_WINDOW = 4096
FFT_HOP = 512
POWER_FLOOR = 1.e-12


@dataclass(frozen=True, slots=True)
class PolyphonicNoteEvent:
    event_id: str
    start_seconds: float
    end_seconds: float
    duration_seconds: float
    pitch_midi: int
    family: str
    program: int
    pan: float
    energy_l: float
    energy_r: float
    rise_dom: float
    rise_r: float
    rise_l: float
    rel_e: float
    oct_below_ratio: float
    views: tuple[str, ...]
    ymt3_supported: bool
    recovered_by: str | None
    acoustic_source: str | None = None
    drum_band_share: float | None = None
    harmonicity: float | None = None
    percussive_artifact: bool = False
    rescue_reason: str | None = None
    rescue_verified: bool = False

    @classmethod
    def from_observation(cls, event_id, row):
        return cls(
            event_id, row["start"], row["end"], round(row["end"] - row["start"], 6),
            row["pitch"], row["family"], row["program"], row["pan"], row["e_l"], row["e_r"],
            row["rise_dom"], row["rise_r"], row["rise_l"], row["rel_e"], row["oct_below_ratio"],
            tuple(sorted(row["views"])), row["ymt3_supported"], row.get("recovered_by"),
            row.get("acoustic_source"), row.get("drum_band_share"), row.get("harmonicity"),
            row.get("percussive_artifact", False), row.get("rescue_reason"), row.get("rescue_verified", False),
        )

    def to_dict(self):
        row = asdict(self)
        row["views"] = list(self.views)
        return row


def cache_policy(other_sha256, accompaniment_sha256):
    return {
        "schema_version": SCHEMA_VERSION,
        "model_id": MODEL_ID,
        "checkpoint_sha256": CKPT_SHA256,
        "other_sha256": other_sha256,
        "accompaniment_sha256": accompaniment_sha256,
        "views": list(VIEWS),
        "soft_cross_cancel": SOFT_CROSS_CANCEL,
    }


def cache_key(policy):
    return fingerprint(policy)[:24]


def _validate_note(row, view):
    if not isinstance(row, dict):
        return False
    start, end = row.get("start"), row.get("end")
    pitch, program = row.get("pitch"), row.get("program")
    stem = "accompaniment" if view == "acc_mid" else "other"
    return (
        row.get("view", view) == view
        and row.get("source_stem", stem) == stem
        and type(start) in (int, float) and type(end) in (int, float)
        and math.isfinite(start) and math.isfinite(end) and 0 <= start < end
        and type(pitch) is int and 0 <= pitch <= 127
        and type(program) is int and 0 <= program <= 127
        and isinstance(row.get("family"), str) and row["family"] in FAMILIES
    )


def _shipped_digests():
    path = checked_path(CACHE_DIR / 'shipped_sha256.json')
    try:
        with path.open(encoding='utf-8') as source:
            result = json.load(source)
            if not isinstance(result, dict) or not all(isinstance(x, str) and len(x)==64 for x in result.values()):
                raise ValueError("invalid shipped digests")
            return result
    except (OSError, ValueError) as exc:
        raise ValueError(f'无法读取随程序提供的 v3 缓存摘要 {path}') from exc


def runtime_cache_dir(value=None):
    from platform_runtime import yourmt3_paths
    folder = checked_path(value if value is not None else yourmt3_paths()[2])
    if folder.is_relative_to(CACHE_DIR.resolve()):
        raise ValueError("随附多音缓存只读")
    return folder


def validate_transcription(payload, audio=None, *, shipped=False):
    duration = payload.get("duration_seconds")
    rate, channels = payload.get("sample_rate"), payload.get("channels")
    if (type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0
            or type(rate) is not int or not 8000 <= rate <= 384000
            or type(channels) is not int or channels not in (1, 2)
            or audio and (rate, channels, duration) != audio
            or not math.isfinite(payload.get("side_mid_ratio", 0.))):
        raise ValueError("转录音频参数不符")
    tracks = payload["tracks"]
    if set(tracks) != set(VIEWS) or not any(tracks.values()):
        raise ValueError("转录视图缺失或全部为空")
    for view, notes in tracks.items():
        for note in notes:
            if (not _validate_note(note, view) or note["end"] > duration + (.5 if shipped else .05)
                    or note["start"] >= duration + (.5 if shipped else 0) or any(isinstance(v, float) and not math.isfinite(v)
                                                       for v in note.values())):
                raise ValueError("转录音符越界或数值无效")


def load_ymt3_cache(bindings, cache_dir=None, *, expected_sha256=None):
    """Read a matching cache, retaining raw audio-file seconds in every view."""
    if not all(bindings.get(name, {}).get("sha256") for name in ("other", "accompaniment")):
        return None
    policy = cache_policy(bindings["other"]["sha256"], bindings["accompaniment"]["sha256"])
    key = cache_key(policy)
    shipped = _shipped_digests().get(key)
    runtime = runtime_cache_dir(cache_dir)
    folders = (CACHE_DIR,) if shipped else (runtime,)
    for folder in dict.fromkeys(folders):
        path = checked_path(folder / f"ymt3_v1_{key}.json.gz")
        if path.parent != folder.resolve():
            raise ValueError("缓存文件指向目录之外")
        try:
            compressed = path.read_bytes()
        except FileNotFoundError:
            if shipped or expected_sha256:
                raise ValueError(f"缺少 SHA-256 已绑定的多音缓存 {path}")
            continue
        except OSError as exc:
            raise ValueError(f"无法读取 v3 多音缓存 {path}") from exc
        digest = hashlib.sha256(compressed).hexdigest()
        trusted = (shipped, expected_sha256)
        if any(expected is not None and expected != digest for expected in trusted):
            raise ValueError(f"v3 多音缓存 SHA-256 不符 {path}")
        try:
            payload = json.loads(gzip.decompress(compressed))
        except (OSError, EOFError, zlib.error, ValueError, UnicodeError) as exc:
            raise ValueError(f"v3 多音缓存损坏 {path}") from exc
        if (not isinstance(payload, dict)
                or type(payload.get("schema_version")) is not int
                or payload["schema_version"] != SCHEMA_VERSION
                or payload.get("binding") != policy
                or cache_key(payload["binding"]) != key
                or payload.get("key") != key):
            raise ValueError(f"v3 多音缓存绑定不符 {path}")
        tracks = payload.get("tracks")
        if (not isinstance(tracks, dict) or set(tracks) != set(VIEWS)
                or any(not isinstance(tracks[view], list)
                       or not all(_validate_note(row, view) for row in tracks[view]) for view in VIEWS)):
            raise ValueError(f"v3 多音缓存视图或音符格式无效 {path}")
        # Old offline fixtures contain tracks only. Live inputs always require audio metadata.
        if "duration_seconds" in payload or bindings["other"].get("path"):
            # Digest-pinned legacy tracks can include final padded model frames.
            validate_transcription(payload, shipped=bool(shipped))
        return {**payload, "cache_sha256": digest, "cache_path": str(path), "shipped": bool(shipped)}
    return None


def _program_family(row):
    program = row["program"]
    # Explicit MIDI percussion tracks can reuse any program index.
    if row["family"] == "drums":
        return "drums"
    if 112 <= program <= 119:
        return "unpitched_percussion"
    if 120 <= program <= 127:
        return "sound_effects"
    return row["family"]


def song_observations(payload, bindings):
    """Convert the two source-local axes independently into song seconds."""
    for view in VIEWS:
        source = "accompaniment" if view == "acc_mid" else "other"
        offset = float(bindings[source].get("offset_seconds", 0.0))
        for row in payload["tracks"][view]:
            yield {**row, "view": view, "family": _program_family(row), "start": round(row["start"] + offset, 6),
                   "end": round(row["end"] + offset, 6)}


@lru_cache(maxsize=512)
def _harmonic_band_weights(rate, pitch, harmonics):
    """Integrate the portion of each FFT bin within the requested narrow bands."""
    width = rate / FFT_WINDOW
    f0 = 440 * 2 ** ((pitch - 69) / 12)
    ratios = 2 ** (-.38 / 12), 2 ** (.38 / 12)
    weights = np.zeros(FFT_WINDOW // 2 + 1, dtype=np.float32)
    for harmonic in range(1, harmonics + 1):
        low, high = (f0 * harmonic * ratio / width for ratio in ratios)
        bins = np.arange(max(0, math.ceil(low - .5)), min(len(weights), math.floor(high + .5) + 1))
        portion = np.maximum(0, np.minimum(bins + .5, high) - np.maximum(bins - .5, low))
        weights[bins] = np.maximum(weights[bins], portion)
    bins = np.flatnonzero(weights)
    return bins, weights[bins]


def _channel_power(samples):
    """One-sided Hann-window power with equal gain for every stem and channel."""
    window = np.hanning(FFT_WINDOW + 1)[:-1].astype(np.float32)
    padded = np.pad(samples, ((FFT_WINDOW // 2, FFT_WINDOW // 2), (0, 0)))
    frames = np.lib.stride_tricks.sliding_window_view(padded, FFT_WINDOW, axis=0)[::FFT_HOP]
    output = np.empty((len(frames), FFT_WINDOW // 2 + 1), dtype=np.float32)
    for start in range(0, len(frames), 128):
        block = frames[start:start + 128]
        magnitude = np.abs(rfft(block * window, axis=-1))
        output[start:start + len(block)] = np.square(magnitude).mean(axis=1)
    output *= 2 / (FFT_WINDOW * np.dot(window, window))
    output[:, [0, -1]] *= .5
    return output


def _aligned_drum_samples(binding, origin, rate, sample_count):
    """Read the drum segment on the sample axis already used by the other stem."""
    path = checked_path(binding["path"])
    if not path.is_file():
        return None, None
    expected = binding.get("sha256")
    if expected and digest_file(path) != expected:
        raise ValueError("器乐原音频 SHA-256 不符: drums")
    offset = float(binding.get("offset_seconds", 0.))
    with sf.SoundFile(path) as audio:
        native_rate = audio.samplerate
        span = offset, offset + len(audio) / native_rate
        stop = origin + sample_count / rate
        if origin >= span[1] or stop <= span[0]:
            return None, None
        left = max(0, math.floor((origin - offset) * native_rate) - 16)
        right = min(len(audio), math.ceil((stop - offset) * native_rate) + 16)
        audio.seek(left)
        drums = audio.read(right - left, dtype="float32", always_2d=True)
    if native_rate != rate:
        gcd = math.gcd(native_rate, rate)
        drums = resample_poly(drums, rate // gcd, native_rate // gcd, axis=0)
    shift = ((origin - offset) - left / native_rate) * rate
    if abs(shift - round(shift)) < 1.e-7:
        first = int(round(shift))
        out = np.zeros((sample_count, drums.shape[1]), dtype=np.float32)
        dest = max(0, -first)
        src = max(0, first)
        count = min(sample_count - dest, len(drums) - src)
        if count > 0:
            out[dest:dest + count] = drums[src:src + count]
    else:
        locations = shift + np.arange(sample_count)
        out = np.column_stack([np.interp(locations, np.arange(len(drums)), channel, left=0., right=0.)
                               for channel in drums.T]).astype(np.float32)
    return out, span


class StereoAnalyzer:
    """Pitch-band energy and onset shape on the song clock."""

    def __init__(self, path, offset, start, end, *, acoustic_source="other", drums=None):
        self.start_s, self.end_s = start, end
        self.acoustic_source = acoustic_source
        self._drums_binding = drums if acoustic_source == "other" and drums and drums.get("path") else None
        self._narrow_power = None
        self._drums_power = None
        self._drums_span = None
        window, hop = FFT_WINDOW, FFT_HOP
        with sf.SoundFile(path) as audio:
            self.sr = audio.samplerate
            left = min(len(audio), max(0, int((start - offset - .5) * self.sr)))
            right = min(len(audio), int((end - offset + .5) * self.sr))
            audio.seek(left)
            samples = audio.read(max(0, right - left), dtype="float32", always_2d=True)
        self.t0 = left / self.sr + offset
        self._sample_end = self.t0 + len(samples) / self.sr
        self.has_stereo = samples.shape[1] >= 2
        self.valid = len(samples) >= window
        self.y = samples
        if not self.valid:
            return
        left, right = samples[:, 0], samples[:, min(1, samples.shape[1] - 1)]
        mid = (left + right) * .5
        self.bandL = self._bands(left, window, hop)
        self.bandR = self._bands(right, window, hop) if self.has_stereo else self.bandL
        self.bandM = self._bands(mid, window, hop) if self.has_stereo else self.bandL
        self.bandLc = np.maximum(0, self.bandL - .70 * self.bandR)
        self.bandRc = np.maximum(0, self.bandR - .70 * self.bandL)

    def _bands(self, signal, window, hop):
        bins, times, spectrum = stft(signal, fs=self.sr, nperseg=window, noverlap=window - hop)
        magnitudes = np.abs(spectrum)
        del spectrum
        self.times = times + self.t0
        width = self.sr / window
        result = np.zeros((len(times), 88), dtype=np.float32)
        for pos in range(88):
            frequency = 440 * 2 ** ((pos + 21 - 69) / 12)
            low = max(1, math.floor(frequency * 2 ** (-.38 / 12) / width))
            high = min(len(bins) - 1, math.ceil(frequency * 2 ** (.38 / 12) / width))
            if low <= high:
                result[:, pos] = magnitudes[low:high + 1].max(axis=0)
        return result

    def _bounds(self, start, end):
        first, last = np.searchsorted(self.times, [start, end])
        first = min(int(first), len(self.times) - 1)
        return slice(first, max(first + 1, int(last)))

    def covers(self, seconds):
        return self.valid and self.t0 <= seconds < self._sample_end

    def measure_note(self, seconds, pitch, force_side=None, *, end=None):
        diagnostics = (self.note_diagnostics(seconds, pitch, end) if end is not None
                       else {"acoustic_source": self.acoustic_source if self.covers(seconds) else None})
        if not self.covers(seconds) or not 21 <= pitch <= 108:
            return dict(pan=0., e_l=0., e_r=0., rise_dom=0., rise_r=0., rise_l=0.,
                        rel_e=0., oct_below_ratio=0., **diagnostics)
        pos = pitch - 21
        attack = self._bounds(seconds - .025, seconds + .14)
        before = self._bounds(seconds - .16, seconds - .035)
        left = float(self.bandL[attack, pos].max())
        right = float(self.bandR[attack, pos].max())
        mid = float(self.bandM[attack, pos].max())
        pan_l, pan_r = left, right
        if pos + 12 < 88:
            octave_l = float(self.bandL[attack, pos + 12].max())
            octave_r = float(self.bandR[attack, pos + 12].max())
            if left + right < .30 * (octave_l + octave_r):
                pan_l += .5 * octave_l
                pan_r += .5 * octave_r
        pan = (pan_r - pan_l) / max(pan_r + pan_l, 1.e-8)

        def rise(band):
            crest = float(band[attack, pos].max())
            baseline = float(np.median(band[before, pos]))
            return float(np.clip(1 - baseline / max(crest, 1.e-8), 0, 1))

        band_l = self.bandLc if self.bandLc[attack, pos].max() > .18 * left else self.bandL
        band_r = self.bandRc if self.bandRc[attack, pos].max() > .18 * right else self.bandR
        rise_l, rise_r = rise(band_l), rise(band_r)
        if force_side == "L" or (force_side is None and pan < -.15):
            dominant, growth = band_l, rise_l
        elif force_side == "R" or (force_side is None and pan > .15):
            dominant, growth = band_r, rise_r
        else:
            dominant, growth = self.bandM, rise(self.bandM)
        ratio = (float(dominant[attack, pos - 12].max()) / max(1.e-8, float(dominant[attack, pos].max()))
                 if pos >= 12 else 0.)
        peak = max(float(self.bandL[attack].max()), float(self.bandR[attack].max()), 1.e-8)
        return dict(pan=round(pan, 4), e_l=round(left, 5), e_r=round(right, 5),
                    rise_dom=round(growth, 4), rise_l=round(rise_l, 4), rise_r=round(rise_r, 4),
                    rel_e=round(max(left, right, mid) / peak, 4), oct_below_ratio=round(ratio, 3),
                    **diagnostics)

    def note_diagnostics(self, seconds, pitch, end):
        result = dict(acoustic_source=None, drum_band_share=None, harmonicity=None)
        if not self.covers(seconds) or not 21 <= pitch <= 108:
            return result
        result["acoustic_source"] = self.acoustic_source
        if self._narrow_power is None:
            if self._drums_binding:
                samples, drums_span = _aligned_drum_samples(
                    self._drums_binding, self.t0, self.sr, len(self.y))
                if samples is not None:
                    self._drums_power = _channel_power(samples)
                    self._drums_span = drums_span
            self._narrow_power = _channel_power(self.y)
        if self._drums_span and self._drums_span[0] <= seconds < self._drums_span[1]:
            stop = min(seconds + .090, self._sample_end, self._drums_span[1])
            first, last = np.searchsorted(self.times, (seconds, stop))
            bins, weight = _harmonic_band_weights(self.sr, pitch, 2)
            drums_power = float((self._drums_power[first:last, bins] @ weight).sum())
            other_power = float((self._narrow_power[first:last, bins] @ weight).sum())
            if drums_power + other_power > POWER_FLOOR * (last - first):
                result["drum_band_share"] = drums_power / (drums_power + other_power)
        if end is not None and end - seconds > .025:
            first, last = np.searchsorted(self.times, (seconds + .025, min(end, self._sample_end)))
            if last - first >= 2:
                body = self._narrow_power[first:last].sum(axis=0)
                total = float(body.sum())
                if total > POWER_FLOOR * (last - first):
                    bins, weight = _harmonic_band_weights(self.sr, pitch, 6)
                    result["harmonicity"] = float(np.clip(body[bins] @ weight / total, 0., 1.))
        return result

    def holds_pitch(self, seconds, pitch, attack_energy):
        """Check that the previous pitch still has a measurable tail in other."""
        if (self.acoustic_source != "other" or not self.valid or not self.t0 <= seconds < self._sample_end
                or not 21 <= pitch <= 108):
            return False
        frames = self._bounds(seconds - .022, seconds + .022)
        band = np.maximum(self.bandL[frames, pitch - 21], self.bandR[frames, pitch - 21])
        return bool(np.median(band) >= max(1.e-5, .08 * attack_energy))

    def verify_motif_turn(self, seconds, pitch, stop):
        """3.3 only. Resolve adjacent semitones in the original stereo samples."""
        if (self.acoustic_source != "other" or not self.covers(seconds) or not 21 <= pitch <= 108
                or stop - seconds < .09):
            return None
        end = min(stop, self._sample_end)
        row = self.measure_note(seconds, pitch, end=end)
        if ((row["drum_band_share"] or 0.) >= .45 or row["rise_dom"] < .42 or row["rel_e"] < .12
                or max(row["e_l"], row["e_r"]) < 1.e-5):
            return None
        # The coarse pitch bands can share FFT bins. Require a resolved local maximum
        # and a rise at that same frequency, not just a loud neighbouring note.
        size = round(self.sr * min(.16, end - seconds))
        center = round((seconds - self.t0) * self.sr)
        if size < .09 * self.sr or center < size or center + size > len(self.y):
            return None
        nfft = 1 << (size.bit_length() + 2)
        window = np.hanning(size)[:, None]
        def spectrum(at):
            return np.abs(np.fft.rfft(self.y[at:at + size] * window, nfft, axis=0)).max(axis=1)
        after = spectrum(center)
        before = spectrum(center - size)
        target = 440 * 2 ** ((pitch - 69) / 12) * nfft / self.sr
        lo, hi = max(1, math.floor(target / 1.06)), min(len(after) - 1, math.ceil(target * 1.06))
        if hi <= lo:
            return None
        peak = lo + int(np.argmax(after[lo:hi + 1]))
        error = 12 * math.log2(peak / target)
        growth = 1 - float(before[lo:hi + 1].max() / max(after[peak], 1.e-9))
        if (abs(error) > .40 or growth < .30 or after[peak] <= max(after[lo], after[hi]) * 1.25):
            return None
        # A growing, stronger fundamental can explain this peak as a partial.
        # Check its narrow band here instead of using overlapping coarse low bins.
        for divisor in (2, 3, 4):
            lower = peak / divisor
            band = slice(max(1, math.floor(lower * .98)), math.ceil(lower * 1.02) + 1)
            power = after[band].max()
            if power >= after[peak] and before[band].max() < .70 * power:
                return None
        # A recovered pitch ends at its observed release or the next beat, whichever comes first.
        bounds = self._bounds(seconds, end)
        envelope = np.maximum(self.bandL[bounds, pitch - 21], self.bandR[bounds, pitch - 21])
        crest = int(np.argmax(envelope[:max(1, round(size / FFT_HOP))]))
        quiet = envelope < .20 * envelope[crest]
        release = np.flatnonzero(quiet[crest:-1] & quiet[crest + 1:])
        if len(release):
            end = min(end, float(self.times[bounds.start + crest + release[0]]))
        return dict(row, spectral_rise=round(growth, 4), peak_error_semitones=round(error, 4),
                    spectral_end=end)

    def has_local_reattack(self, seconds, pitch, side):
        """Check for a pitch-specific valley immediately before a renewed rise."""
        if not self.covers(seconds) or not 21 <= pitch <= 108:
            return False
        band = {"L": self.bandLc, "R": self.bandRc}.get(side, self.bandM)
        pos = pitch - 21
        before = band[self._bounds(seconds - .135, seconds - .032), pos]
        valley = band[self._bounds(seconds - .030, seconds + .030), pos]
        after = band[self._bounds(seconds + .030, seconds + .105), pos]
        crest = min(float(before.max()), float(after.max()))
        return bool(crest >= 1.e-5 and len(valley) >= 2 and
                    np.any(np.maximum(valley[:-1], valley[1:]) < .62 * crest))

    def has_restrike(self, pitch, earlier, later, side):
        """Require two peaks with a channel-local release valley between them."""
        if not self.valid or not 21 <= pitch <= 108 or later - earlier < .045:
            return False
        if side is None:
            return any(self.has_restrike(pitch, earlier, later, ch) for ch in ("L","R","mid","left","right"))
        band = {"L": self.bandLc, "R": self.bandRc, "mid": self.bandM,
                "left": self.bandL, "right": self.bandR}[side]
        pos = pitch - 21
        first = self._bounds(earlier - .025, min(earlier + .08, later - .035))
        valley = self._bounds(earlier + .035, later - .025)
        second = self._bounds(later - .022, later + .075)
        peak1, peak2 = float(band[first, pos].max()), float(band[second, pos].max())
        if min(peak1, peak2) < 1.e-5:
            return False
        trough = band[valley, pos]
        # Two consecutive low frames keep a single noisy dip from acting as a release.
        return bool(len(trough) >= 2 and
                    np.any(np.maximum(trough[:-1], trough[1:]) < .55 * min(peak1, peak2)))


def basic_pitch_available():
    return (ROOT / MODEL_REL).is_file()


@lru_cache(maxsize=1)
def _basic_pitch_session():
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    return ort.InferenceSession(str(ROOT / MODEL_REL), options, providers=['CPUExecutionProvider'])


def _basic_pitch_frames(signal, rate):
    """Keep the model's native frames without importing a MIDI exporter."""
    frame_samples = 256
    window_samples = 2 * rate - frame_samples
    overlap = 15
    half_overlap_samples = overlap * frame_samples
    step = window_samples - 2 * half_overlap_samples
    # The verified stereo path sent PCM16 into Basic Pitch. Keep that input
    # conversion byte-for-byte, using an in-memory WAV instead of a temp file.
    with BytesIO() as audio:
        sf.write(audio, signal, rate, format='WAV', subtype='PCM_16')
        audio.seek(0)
        samples, _ = sf.read(audio, dtype='float32')
    frame_count = len(samples) * (rate // frame_samples) // rate
    samples = np.pad(samples, (half_overlap_samples, 0))
    session = _basic_pitch_session()
    notes, onsets = [], []
    for i in range(0, len(samples), step):
        window = samples[i:i + window_samples]
        if len(window) < window_samples:
            window = np.pad(window, (0, window_samples - len(window)))
        note, onset = session.run(['StatefulPartitionedCall:1', 'StatefulPartitionedCall:2'],
                                  {'serving_default_input_2:0': window[None, :, None]})
        notes.append(note[0, overlap:-overlap])
        onsets.append(onset[0, overlap:-overlap])
    return np.concatenate(onsets)[:frame_count], np.concatenate(notes)[:frame_count]


def run_stereo_bp_section(spec, side):
    """Extract peaks on the native 256/22050-second Basic Pitch frame axis."""
    if not spec.valid or not spec.has_stereo or len(spec.y) < spec.sr // 2:
        return []
    import librosa

    index = 0 if side == "L" else 1
    signal = spec.y[:, index] - .35 * spec.y[:, 1 - index]
    rate, hop = 22050, 256 / 22050
    if rate != spec.sr:
        signal = librosa.resample(signal, orig_sr=spec.sr, target_sr=rate)
    onsets, activations = _basic_pitch_frames(signal, rate)
    found = []
    for pos in range(88):
        peaks = find_peaks(np.r_[0., onsets[:, pos], 0.], height=.25, distance=4)[0] - 1
        for idx in peaks:
            start = float(spec.t0 + idx * hop)
            if not spec.start_s <= start < spec.end_s:
                continue
            active = float(activations[idx:idx + 5, pos].max())
            if active < .20:
                continue
            tail = activations[idx:, pos]
            release = np.flatnonzero(tail < max(.12, active * .28))
            count = int(release[0]) if len(release) else len(tail)
            end = min(spec.end_s, start + max(.06, count * hop))
            pitch = pos + 21
            found.append({
                **spec.measure_note(start, pitch, side), "start": round(start, 6), "end": round(end, 6),
                "pitch": pitch, "family": "guitar", "program": 24, "view": f"bp_soft_{side.lower()}",
                "bp_onset": round(float(onsets[idx, pos]), 4), "bp_act": round(active, 4),
            })
    return found


def in_intervals(seconds, intervals):
    return any(row["start_seconds"] <= seconds < row["end_seconds"] for row in intervals)


def _weight(view, pan):
    if view in ("other_soft_l", "other_soft_r"):
        side_pan = pan if view.endswith("_r") else -pan
        return 1.15 if side_pan > .08 else (.75 if side_pan > -.15 else .40)
    return {"other_mid": 1.08, "acc_mid": .96}.get(view, 1.)


def _merge_cluster(cluster):
    cluster = [{**row, "family": _program_family(row)} for row in cluster]
    per_view = {}
    for row in cluster:
        per_view.setdefault(row["view"], row)
    evidence = sorted(per_view.values(), key=lambda row: (-row["view_weight"], row["start"], row["view"]))
    by_family = defaultdict(float)
    for row in evidence:
        by_family[row["family"]] += row["view_weight"] * (1.2 if row["family"] in MELODIC_FAMILIES else .85)
    family = min(by_family, key=lambda item: (-by_family[item], item))
    non_pitched = family in NON_PITCHED_FAMILIES
    # Coverage from a percussion-labeled observation cannot corroborate a tonal
    # winner at the same time and pitch, or extend its measured time range.
    evidence = [row for row in evidence if (row["family"] in NON_PITCHED_FAMILIES) == non_pitched]
    cluster = [row for row in cluster if (row["family"] in NON_PITCHED_FAMILIES) == non_pitched]
    anchor = cluster[0]
    representative = evidence[0]
    views = {row["view"] for row in evidence}
    source = representative.get("acoustic_source")
    acoustic_evidence = [row for row in evidence if row.get("acoustic_source") == source]
    if anchor.get("acoustic_source") != source:
        anchor = representative
    return {
        **anchor, "start": representative["start"], "end": max(row["end"] for row in cluster),
        "family": family, "program": next(row["program"] for row in evidence if row["family"] == family),
        "rise_dom": max(row["rise_dom"] for row in acoustic_evidence),
        "rel_e": max(row["rel_e"] for row in acoustic_evidence),
        "views": views, "ymt3_supported": any(view in VIEWS for view in views),
    }


def is_percussive_artifact(row):
    share = row.get("drum_band_share")
    if row.get("acoustic_source") != "other" or share is None:
        return False
    rise = row["rise_dom"]
    if row["views"] == {"acc_mid"} and (share >= .55 or (rise < .15 and share >= .40)):
        return True
    harmonicity = row.get("harmonicity")
    return share >= .78 and rise < .25 and harmonicity is not None and harmonicity < .12


def independent_octave(note, low):
    ratio, energy = note["oct_below_ratio"], note["rel_e"]
    if note["family"] == "piano" and energy >= .65 and ratio < 1.6:
        return True
    views = set(note["views"])
    rise = note["rise_dom"]
    stereo = sum(v.startswith("other_") for v in views) >= 2 or len(views) >= 3
    centered = views == {"other_mid", "acc_mid"} and rise >= .8
    separate = (rise >= low["rise_dom"] + .16 or abs(note["pan"] - low["pan"]) > .18
                or rise >= .88 and low["rise_dom"] < .78)
    return (stereo or centered) and energy >= .24 and ratio < 2.6 and rise >= .5 and separate


def build_clean_events(observations, spec, rest_intervals=(), *, return_rescue_pool=False,
                       voice_policy_version="3.1"):
    """Combine views and optionally return marginal events for sparse-bar review."""
    measured = []
    for row in observations:
        if in_intervals(row["start"], rest_intervals):
            continue
        measurement = ({k: row[k] for k in ("pan", "e_l", "e_r", "rise_dom", "rise_l", "rise_r", "rel_e",
                                             "oct_below_ratio")}
                       if row["view"].startswith("bp_soft_") else spec.measure_note(row["start"], row["pitch"]))
        measured.append({**row, **measurement, "view_weight": _weight(row["view"], measurement["pan"])})
    measured.sort(key=lambda row: (row["pitch"], row["start"], -row["view_weight"], row["view"],
                                   row["family"], row["program"], -row["end"]))
    clusters = []
    for row in measured:
        if (clusters and row["pitch"] == clusters[-1][0]["pitch"]
                and row["start"] - clusters[-1][0]["start"] <= .055 + 1.e-9):
            clusters[-1].append(row)
        else:
            clusters.append([row])

    cleaned, rescue_pool = [], []
    diagnostics = getattr(spec, "note_diagnostics", None)
    by_pitch = defaultdict(list)
    for cluster in clusters:
        row = _merge_cluster(cluster)
        if diagnostics is not None:
            row.update(diagnostics(row["start"], row["pitch"], row["end"]))
        row["percussive_artifact"] = is_percussive_artifact(row)
        if row["percussive_artifact"] or row["family"] in NON_PITCHED_FAMILIES:
            cleaned.append(row)
            continue
        duration = row["end"] - row["start"]
        short_pad = row["family"] in PAD_FAMILIES and duration < .16 and (row["rise_dom"] < .55 or len(row["views"]) == 1)
        if (voice_policy_version == "3.3" and short_pad and row.get("acoustic_source") == "other"
                and sum(v.startswith("other_") for v in row["views"]) >= 2
                and row["rise_dom"] >= .35 and row["rel_e"] >= .20 and (row.get("drum_band_share") or 0.) < .45):
            # Preserve acoustic evidence without feeding extra chord fragments
            # into the legacy repeated-inner-line search.
            row["retained_for_motif"] = True
            short_pad = False
        side = {"other_soft_l": ("rise_l", -1.), "other_soft_r": ("rise_r", 1.)}.get(
            next(iter(row["views"]))) if len(row["views"]) == 1 else None
        side_rejected = side and (side[1] * row["pan"] < -.05 or row[side[0]] < .30)
        if short_pad or side_rejected:
            if return_rescue_pool:
                if side_rejected and side[1] * row["pan"] > 0. and .20 <= row[side[0]] < .30:
                    rescue_pool.append({**row, "rescue_reason": "near_threshold_side"})
                elif short_pad and (row["rise_dom"] >= .22 or len(row["views"]) >= 2):
                    rescue_pool.append({**row, "rescue_reason": "short_pad_attack"})
                elif voice_policy_version == "3.3" and row.get("acoustic_source") == "other":
                    rescue_pool.append({**row, "rescue_reason": "motif_spectrum_only"})
            continue
        cleaned.append(row)
        by_pitch[row["pitch"]].append(row)

    def harmonic(row):
        ratio = row["oct_below_ratio"]
        if row["family"] == "piano" and row["rel_e"] >= .65 and ratio < 1.6:
            return False
        if ratio < (1.15 if row["pitch"] < 90 else .85):
            return False
        return any(abs(low["start"] - row["start"]) <= .060 and abs(low["pan"] - row["pan"]) <= .35
                   for low in by_pitch[row["pitch"] - 12])

    def order(row):
        return row["start"], row["pitch"]

    if voice_policy_version in ("3.2", "3.3"):
        kept = defaultdict(list)

        def partial(row):
            pitch = row["pitch"]
            for interval in (12, 24):
                for low in kept[pitch - interval]:
                    if (abs(low["start"] - row["start"]) > .06 or abs(low["pan"] - row["pan"]) > .35
                            or independent_octave(row, low)):
                        continue
                    if interval == 12 and row["oct_below_ratio"] >= (1.15 if pitch < 90 else .85):
                        return True
                    if (interval == 24 and low["rel_e"] > 2 * row["rel_e"]
                            and abs(low["pan"] - row["pan"]) <= .18
                            and row["rise_dom"] <= low["rise_dom"] + .1):
                        return True
            return False

        events = []
        for row in sorted(cleaned, key=lambda n:n["pitch"]):
            if not row["percussive_artifact"] and row["family"] not in NON_PITCHED_FAMILIES:
                if partial(row):
                    continue
                # A candidate held only for motif review cannot suppress a
                # previously independent upper voice as a presumed harmonic.
                if not row.get("retained_for_motif"):
                    kept[row["pitch"]].append(row)
            events.append(row)
        events.sort(key=order)
        if return_rescue_pool:
            return events, sorted((n for n in rescue_pool if not partial(n)), key=order)
        return events

    events = sorted((row for row in cleaned if row["percussive_artifact"]
                     or row["family"] in NON_PITCHED_FAMILIES or not harmonic(row)), key=order)
    if return_rescue_pool:
        return events, sorted((row for row in rescue_pool if not harmonic(row)), key=order)
    return events
