"""Export one offline listening batch using the shared player and aligned source tracks."""
import argparse
import base64
import hashlib
import io
import json
import math
from pathlib import Path
import tempfile

import numpy as np
from scipy.signal import resample_poly
import soundfile as sf

WEB = Path(__file__).resolve().parents[1] / 'HTML/web/listening_review'
RATE = 32000


def file_hash(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def read_clip(source, start, length, verified):
    path = Path(source['path'])
    expected = source['sha256']
    if path not in verified:
        verified[path] = file_hash(path)
    if verified[path] != expected:
        raise ValueError(f'音轨与题单的来源不符 {path}')
    with sf.SoundFile(path) as track:
        rate = track.samplerate
        offset = round((start - source.get('offset_seconds', 0)) * rate)
        if offset < 0:
            raise ValueError(f'选段早于音轨起点 {path}')
        track.seek(offset)
        raw = track.read(round(length * rate), dtype='float32', always_2d=True)
    if abs(len(raw) / rate - length) > .002:
        raise ValueError(f'选段超出音轨 {path}')
    divisor = math.gcd(RATE, rate)
    clip = resample_poly(raw.mean(axis=1), RATE // divisor, rate // divisor)
    n = round(length * RATE)
    return np.pad(clip[:n], (0, max(0, n-len(clip))))


def demo(events, start, length):
    audio = np.zeros(round(length * RATE), dtype=np.float32)
    for begin, end, pitch, timbre in events:
        lo = max(0, round((begin - start) * RATE))
        hi = min(len(audio), round((end - start) * RATE))
        if hi <= lo:
            continue
        time = np.arange(lo, hi) / RATE + start - begin
        freq = 440 * 2 ** ((pitch - 69) / 12)
        weights = (1, .48, .28, .16, .08, .04) if timbre == 'guitar' else (1, .32, .12)
        attack = .008 if timbre == 'guitar' else .012
        env = np.clip(time / attack, 0, 1) * np.clip((end - begin - time) / .035, 0, 1)
        tone = np.zeros_like(time)
        for harmonic, weight in enumerate(weights, 1):
            if harmonic * freq < RATE / 2:
                decay = (1.45 + .24 * harmonic) if timbre == 'guitar' else .4
                tone += weight * np.sin(2 * np.pi * freq * harmonic * time) * np.exp(-decay * time)
        audio[lo:hi] += env * tone
    return audio


def rms(audio):
    return float(np.sqrt(np.mean(audio.astype(np.float64) ** 2)))


def level(audio, target):
    return min(target / max(rms(audio), 1e-8), .87 / max(np.max(np.abs(audio)), 1e-8))


def encode(audio):
    stream = io.BytesIO()
    sf.write(stream, audio, RATE, format='FLAC', subtype='PCM_16')
    return base64.b64encode(stream.getvalue()).decode('ascii')


def prepare(card, sources, verified):
    c = dict(card)
    start, end = c['start'], c['end']
    if not start <= c['a'] < c['b'] <= end:
        raise ValueError(f"题目时间越界 {c['id']}")
    tracks = {k: read_clip(sources[k], start, end-start, verified) for k in ('mix','vocal','backing')}
    sample = tracks['mix']
    step = max(1, len(sample) // 500)
    c['peaks'] = [round(float(np.max(np.abs(sample[j:j+step]))), 4) for j in range(0, len(sample), step)]
    for key, target in [('mix', .17), ('vocal', .185), ('backing', .17)]:
        tracks[key] *= level(tracks[key], target)
    specs = c.pop('variants')
    ref = {k: demo(v, start, end-start) for k, v in specs.items()}
    left, right = c.get('demoFocus', [c['a'], c['b']])
    sl = slice(max(0,round((left-start)*RATE)), max(1,round((right-start)*RATE)))
    compare = [v[sl] for k,v in ref.items() if k in ('A','B')]
    if not compare or min(rms(w) for w in compare) < .0001:
        raise ValueError(f"标出位置没有示范音 {c['id']}")
    # One common gain preserves the common notes and loudness relationship of A and B.
    scale = min(.225 / min(rms(w) for w in compare), .87 / max(np.max(np.abs(w)) for w in ref.values()))
    for k,v in ref.items():
        tracks[k] = v * (min(level(v[sl], .21), .87 / max(np.max(np.abs(v)),1e-8)) if k in ('cue','difference') else scale)
    c['audio'] = {k:encode(v) for k,v in tracks.items()}
    return c


def export(manifest, output):
    pack = json.loads(Path(manifest).read_bytes())
    if len({c['id'] for c in pack['cards']}) != len(pack['cards']):
        raise ValueError('题号重复')
    from listening_priority import require_listener_batch
    require_listener_batch(pack['cards'])
    sources = pack.pop('sources')
    verified = {}
    pack['cards'] = [prepare(c, sources[c['sid']], verified) for c in pack['cards']]
    markup = (WEB/'template.html').read_text()
    markup = markup.replace('/* PLAYER_JS */', (WEB/'player.js').read_text())
    markup = markup.replace('PACK_HERE', json.dumps(pack, ensure_ascii=False, separators=(',', ':')).replace('</','<\\/'))
    output = Path(output)
    with tempfile.NamedTemporaryFile(dir=output.parent,suffix='.tmp',mode='w',encoding='utf-8',delete=False) as stream:
        stream.write(markup)
    Path(stream.name).replace(output)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('manifest',type=Path)
    parser.add_argument('output',type=Path)
    args = parser.parse_args()
    export(args.manifest,args.output)
