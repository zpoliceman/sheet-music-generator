"""Create a YourMT3+ v3 cache from two original stem files.

Example on a GPU host with mt3-infer and pretty_midi installed:
    python tools/polyphonic_transcribe_v3.py --other other.wav \
        --accompaniment accompaniment.wav

Times in the saved tracks are relative to sample zero in the corresponding
stem. The score pipeline applies the project's source offsets when reading.
"""

import argparse
from contextlib import contextmanager
import gzip
import io
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def _family(program):
    boundaries = (
        (7, "piano"), (15, "chromatic_percussion"), (23, "organ"),
        (31, "guitar"), (39, "bass"), (55, "strings_ensemble"),
        (79, "wind_brass"), (87, "synth_lead"), (103, "synth_pad"),
        (111, "other"), (119, "unpitched_percussion"), (127, "sound_effects"),
    )
    return next((family for end, family in boundaries if program <= end), "other")


def _midi_notes(midi, pretty_midi, view, source):
    if not isinstance(midi, pretty_midi.PrettyMIDI):
        buffer = io.BytesIO()
        midi.save(file=buffer)
        buffer.seek(0)
        midi = pretty_midi.PrettyMIDI(buffer)
    notes = []
    for instrument in midi.instruments:
        if instrument.is_drum:
            continue
        program = int(instrument.program)
        family = _family(program)
        for note in instrument.notes:
            if note.end - note.start >= .015:
                notes.append(dict(start=round(float(note.start), 5),
                                  end=round(float(note.end), 5), pitch=int(note.pitch),
                                  velocity=int(note.velocity), program=program, family=family,
                                  view=view, source_stem=source))
    return sorted(notes, key=lambda note: (note["start"], note["pitch"], note["program"]))


def _annotate_stereo(notes, audio, rate):
    import numpy as np
    from scipy.signal import stft

    if not notes:
        return
    fft_size, hop = 4096, 1024
    if audio.shape[1] < 2 or len(audio) < fft_size:
        for note in notes:
            note.update(pan=0., energy_l=0., energy_r=0.)
        return
    _, times, left = stft(audio[:, 0], fs=rate, nperseg=fft_size, noverlap=fft_size-hop)
    _, _, right = stft(audio[:, 1], fs=rate, nperseg=fft_size, noverlap=fft_size-hop)
    left, right = np.abs(left), np.abs(right)
    hz_per_bin = rate / fft_size
    pitch_band = 2 ** (.38 / 12)

    def levels(hz, t0, t1):
        lo = max(1, int(np.floor(hz / pitch_band / hz_per_bin)))
        hi = min(left.shape[0] - 1, int(np.ceil(hz * pitch_band / hz_per_bin)))
        if lo > hi:
            return 0., 0.
        return float(left[lo:hi+1, t0:t1].max()), float(right[lo:hi+1, t0:t1].max())

    for note in notes:
        hz = 440 * 2 ** ((note["pitch"] - 69) / 12)
        start, end = note["start"], min(note["end"], note["start"] + .25)
        t0 = min(int(np.searchsorted(times, start - .02)), len(times)-1)
        t1 = max(t0+1, int(np.searchsorted(times, end + .03)))
        energy_l, energy_r = levels(hz, t0, t1)
        if 2 * hz < .45 * rate:
            harmonic_l, harmonic_r = levels(2 * hz, t0, t1)
            if energy_l + energy_r < .3 * (harmonic_l + harmonic_r):
                energy_l += .5 * harmonic_l
                energy_r += .5 * harmonic_r
        pan = (energy_r - energy_l) / max(energy_r + energy_l, 1e-8)
        note.update(pan=round(pan, 4), energy_l=round(energy_l, 5), energy_r=round(energy_r, 5))


def _transcribe_stems(model, pretty_midi, other_path, accompaniment_path, policy):
    import numpy as np
    import soundfile as sf

    def transcribe(audio, rate, view, source):
        midi = model.transcribe(audio.astype(np.float32, copy=False), sr=rate)
        return _midi_notes(midi, pretty_midi, view, source)

    other, rate = sf.read(other_path, dtype="float32", always_2d=True)
    tracks = {view: [] for view in policy["views"]}
    tracks["other_mid"] = transcribe(other.mean(axis=1), rate, "other_mid", "other")
    side_mid_ratio = 0.
    if other.shape[1] >= 2:
        left, right = other[:, 0], other[:, 1]
        mid_rms = float(np.sqrt(np.mean((.5 * (left + right)) ** 2)))
        side_rms = float(np.sqrt(np.mean((.5 * (left - right)) ** 2)))
        side_mid_ratio = round(side_rms / max(mid_rms, 1e-8), 4)
        if mid_rms >= 1e-4 and side_mid_ratio >= .12:
            cancel = policy["soft_cross_cancel"]
            tracks["other_soft_l"] = transcribe(left - cancel * right, rate, "other_soft_l", "other")
            tracks["other_soft_r"] = transcribe(right - cancel * left, rate, "other_soft_r", "other")
    _annotate_stereo([note for view, notes in tracks.items() if view != "acc_mid"
                      for note in notes], other, rate)
    duration, channels = round(len(other) / rate, 4), other.shape[1]
    del other
    accompaniment, acc_rate = sf.read(accompaniment_path, dtype="float32", always_2d=True)
    tracks["acc_mid"] = transcribe(accompaniment.mean(axis=1), acc_rate, "acc_mid", "accompaniment")
    _annotate_stereo(tracks["acc_mid"], accompaniment, acc_rate)
    return dict(schema_version=policy["schema_version"], binding=policy,
                duration_seconds=duration, sample_rate=rate, channels=channels,
                side_mid_ratio=side_mid_ratio, tracks=tracks)


def inspect_audio(paths):
    import numpy as np
    import soundfile as sf
    formats = []
    for path in paths:
        with sf.SoundFile(path) as audio:
            if not (8000 <= audio.samplerate <= 384000 and audio.channels in (1, 2) and len(audio)):
                raise ValueError("分轨音频参数无效")
            formats.append((audio.samplerate, audio.channels, len(audio)))
            if any(not np.isfinite(block).all() for block in audio.blocks(blocksize=65536, dtype="float32")):
                raise ValueError("分轨包含无效采样值")
    if len(set(formats)) != 1:
        raise ValueError("分轨长度、声道或采样率不一致")
    rate, channels, frames = formats[0]
    return rate, channels, round(frames / rate, 4)


@contextmanager
def key_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(".lock")
    if lock.is_symlink():
        raise ValueError("非法锁文件")
    with lock.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            import time
            stream.seek(0)
            while True:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except PermissionError:
                    time.sleep(.25)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)
        yield  # Closing the descriptor releases the lock even on failure.


def _write_cache(path, payload):
    from polyphonic_ir_v3 import runtime_cache_dir, _shipped_digests
    runtime_cache_dir(path.parent)
    if path.is_symlink() or payload["key"] in _shipped_digests():
        raise ValueError("禁止覆盖随附缓存或链接")
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            with gzip.GzipFile(fileobj=output, filename="", mode="wb", compresslevel=6, mtime=0) as stream:
                stream.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                                        allow_nan=False).encode("utf-8"))
            output.close()
            temporary.replace(path)
        finally:
            output.close()
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Extract a content-addressed v3 transcription cache.")
    parser.add_argument("--other", type=Path, required=True, help="Other stem audio")
    parser.add_argument("--accompaniment", type=Path, required=True, help="Accompaniment stem audio")
    parser.add_argument("--cache-dir", type=Path)
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--device", default="cuda")
    args = parser.parse_args(argv)
    from instrumental_entry_gate import checked_path
    from platform_runtime import yourmt3_paths
    from polyphonic_ir_v3 import (cache_key, cache_policy, runtime_cache_dir, load_ymt3_cache,
                                 validate_transcription, _shipped_digests)
    from score_export import sha256

    folder = runtime_cache_dir(args.cache_dir)
    paths = checked_path(args.other), checked_path(args.accompaniment)
    policy = cache_policy(*map(sha256, paths))
    key = cache_key(policy)
    path = folder / f"ymt3_v1_{key}.json.gz"
    bindings = {name: dict(path=str(p), sha256=policy[name + "_sha256"])
                for name, p in zip(("other", "accompaniment"), paths)}
    with key_lock(path):
        audio = inspect_audio(paths)
        cached = load_ymt3_cache(bindings, folder)
        if cached:
            validate_transcription(cached, audio, shipped=cached["shipped"])
        else:
            checkpoint = checked_path(args.checkpoint or yourmt3_paths()[1])
            if sha256(checkpoint) != policy["checkpoint_sha256"]:
                raise ValueError("YourMT3+ checkpoint SHA-256 mismatch")
            import mt3_infer
            import pretty_midi
            model = mt3_infer.load_model("yourmt3", checkpoint_path=str(checkpoint),
                                         device=args.device, auto_download=False)
            payload = _transcribe_stems(model, pretty_midi, *paths, policy)
            validate_transcription(payload, audio)
        if cache_policy(*map(sha256, paths)) != policy:
            raise ValueError("A source stem changed during transcription")
        if not cached:
            _write_cache(path, dict(payload, key=key))
        print(cached["cache_path"] if cached else path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
