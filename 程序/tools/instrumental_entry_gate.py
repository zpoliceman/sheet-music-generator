"""Classify original-song intervals before selecting or quantizing guitar attacks."""
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
import math

import numpy as np
import soundfile as sf
from scipy.ndimage import maximum_filter1d, median_filter
from scipy.signal import find_peaks, resample_poly

from accompaniment_analysis import SongClock
from instrumental_onset_grid import nearest_onset_slot
from instrumental_source_melody import fingerprint
from score_export import read_json, sha256
from workspace_location import local_path

KINDS = ('intro', 'interlude', 'outro', 'instrumental')
AUDIO = ('other', 'accompaniment', 'mix', 'bass')
RATE = 16000
HOP = 160
NFFT = 2048
GRID = 120


def checked_path(raw):
    if '参考资料' in Path(raw).parts:
        raise ValueError('参考资料不可作为运行时音源或缓存')
    path = Path(local_path(str(raw))).resolve()
    if '参考资料' in path.parts:
        raise ValueError('音源或缓存映射至参考资料')
    return path


@lru_cache(maxsize=128)
def _hash(path, size, modified):
    return sha256(path)


def digest_file(path):
    stat = path.stat()
    return _hash(str(path), stat.st_size, stat.st_mtime_ns)


def resolve_sources(shared, sources, source_dir):
    bindings = shared.get('input_binding', {}).get('sources', {})
    requested = bindings if sources is None else sources

    def resolve(name):
        original = bindings.get(name, {})
        spec = requested.get(name)
        if not spec:
            return None
        spec = spec if isinstance(spec, dict) else {'path': spec}
        if not spec.get('path'):
            return None
        # Linux 把 Windows 盘符路径视为相对路径，先按工作区映射再拼接谱源目录。
        raw = Path(local_path(spec['path']))
        path = checked_path(Path(source_dir) / raw if source_dir and not raw.is_absolute() else raw)
        if not path.is_file():
            return None
        digest = digest_file(path)
        if any(x and x != digest for x in (original.get('sha256'), spec.get('sha256'))):
            raise ValueError('器乐原音频 SHA-256 不符: ' + name)
        return {'path': str(path), 'sha256': digest, 'offset_seconds':
                float(spec.get('offset_seconds', original.get('offset_seconds', 0)))}

    found = {name: binding for name in AUDIO if (binding := resolve(name)) is not None}
    if (drums := resolve('drums')) is not None:
        found['drums'] = drums
    return found


def instrument_sections(shared, clock):
    for idx, sec in enumerate(shared.get('sections', []), 1):
        if sec.get('kind') in KINDS:
            yield {**sec, 'section_id': sec.get('id', f'instrumental_section_{idx:03}'),
                   'start_seconds': max(0., sec.get('start_seconds', clock.seconds(sec['start_tick']))),
                   'end_seconds': sec.get('end_seconds', clock.seconds(sec['end_tick']))}


def _mono(data):
    mean = data.mean(axis=1)
    power = np.mean(data ** 2, axis=0)
    if np.mean(mean ** 2) < power.max() * .1225:
        return data[:, int(power.argmax())]
    return mean


@lru_cache(maxsize=96)
def _song_level(path, digest):
    """Robust whole-track RMS scale from equal-time samples, independent of arrangement boundaries."""
    levels = []
    with sf.SoundFile(path) as audio:
        width = min(len(audio), max(1,round(audio.samplerate*.10)))
        if not width:
            return 0.
        for pos in np.unique(np.linspace(0,len(audio)-width,min(48,len(audio)),dtype=int)):
            audio.seek(int(pos))
            data = _mono(audio.read(width,dtype='float32',always_2d=True))
            levels.append(np.sqrt(np.mean(data**2)))
    return float(np.quantile(levels,.90))


def _audio_frames(path, offset, start, end):
    # Pad on both sides so a frame time denotes its centre on the original axis.
    with sf.SoundFile(path) as f:
        rate = f.samplerate
        left = max(0, round((start - offset - .16) * rate))
        right = min(len(f), round((end - offset + .16) * rate))
        if right <= left:
            return None
        f.seek(left)
        data = _mono(f.read(right - left, dtype='float32', always_2d=True))
    div = math.gcd(rate, RATE)
    y = resample_poly(data, RATE // div, rate // div) if rate != RATE else data
    lead = min(round(.16*RATE), max(0,round((offset + left/rate - start)*RATE)))
    trailing = min(round(.16*RATE), max(0,round((end - offset - right/rate)*RATE)))
    if lead or trailing:
        y = np.pad(y, (lead,trailing))
    frames = np.lib.stride_tricks.sliding_window_view(np.pad(y, NFFT // 2), NFFT)[::HOP]
    time = offset + left / rate - lead / RATE + np.arange(len(frames)) * (HOP / RATE)
    return time, frames, (offset + left / rate, offset + right / rate)


def _frame_rms(frames):
    return np.sqrt(np.mean(frames[:, NFFT//3:2*NFFT//3] ** 2, axis=1))


@lru_cache(maxsize=24)
def _features(path, digest, offset, start, end):
    frames_at_time = _audio_frames(path, offset, start, end)
    if frames_at_time is None:
        return None
    time, frames, coverage = frames_at_time
    freq = np.fft.rfftfreq(NFFT, 1 / RATE)
    hz = 440 * 2 ** ((np.arange(21, 109) - 69) / 12)
    bins = np.maximum(1, np.rint(hz * NFFT / RATE).astype(int))
    kernel = np.hanning(NFFT).astype(np.float32)
    bands, flat, conc, rms, flux, dominant = [], [], [], [], [], []
    previous = None
    for i in range(0, len(frames), 384):
        block = frames[i:i+384]
        spectrum = abs(np.fft.rfft(block * kernel)).astype(np.float32)
        broad = spectrum[:, 7:700]
        power = broad ** 2 + 1.e-15
        flat.extend(np.exp(np.log(power).mean(axis=1)) / power.mean(axis=1))
        conc.extend(power.max(axis=1) / power.sum(axis=1))
        dominant.extend(broad.argmax(axis=1))
        rms.extend(_frame_rms(block))
        past = np.vstack((broad[:1] if previous is None else previous, broad[:-1]))
        flux.extend(np.maximum(0., broad - past).sum(axis=1) / (broad.sum(axis=1) + 1.e-8))
        previous = broad[-1:].copy()
        # Sample the peak close to each MIDI fundamental. For bass, retain
        # interpolation between FFT bins instead of counting a whole octave twice.
        values = np.array([spectrum[:, max(1, b - int(h * .018*NFFT/RATE)):
                                       b + int(h * .018*NFFT/RATE) + 1].max(axis=1)
                           for b, h in zip(bins, hz)], dtype=np.float32).T
        bands.append(values)
    return dict(times=time, coverage=coverage, band=np.vstack(bands), song_level=_song_level(path,digest),
                flat=np.asarray(flat), conc=np.asarray(conc),
                rms=np.asarray(rms), flux=np.asarray(flux), dominant=np.asarray(dominant))


def features(binding, start, end):
    return _features(binding['path'], binding['sha256'], binding['offset_seconds'], start, end)


def _drum_rms(binding, start, end):
    sampled = _audio_frames(binding['path'], binding['offset_seconds'], start, end)
    if sampled is None:
        return None
    times, frames, coverage = sampled
    return dict(times=times, coverage=coverage, rms=_frame_rms(frames))


class _DrumIsolation:
    """Compare drums to the clean stems at the same song time."""

    def __init__(self, other, bass, drums):
        self.times = times = other['times']
        covered = (times >= max(other['coverage'][0], drums['coverage'][0])) & (
            times < min(other['coverage'][1], drums['coverage'][1]))
        drum_rms = np.interp(times, drums['times'], drums['rms'], left=0., right=0.)
        other_rms = other['rms']
        bass_rms = (np.interp(times, bass['times'], bass['rms'], left=0., right=0.)
                    if bass is not None else np.zeros_like(times))
        strongest_music = np.maximum(other_rms, bass_rms)
        strong = (drum_rms > np.maximum(1.5e-4, 2.3 * strongest_music)) | (
            (strongest_music < 1.e-5) & (drum_rms >= 1.e-5))
        # Include the early edge of a hit because the direct onset detector
        # and the centred RMS detector can differ by a few frames.
        self.strong = strong = maximum_filter1d(strong, size=9) & covered
        tonal, attacks = self._pitch_evidence(other, drum_rms)
        if bass is not None:
            bass_drums = np.interp(bass['times'], times, drum_rms, left=0., right=0.)
            bass_tonal, bass_attacks = self._pitch_evidence(bass, bass_drums)
            tonal |= np.interp(times, bass['times'], bass_tonal, left=0., right=0.) >= .5
            attacks |= np.interp(times, bass['times'], bass_attacks, left=0., right=0.) >= .5
        self.blocked = strong & ~attacks
        self.tail = strong & tonal

    @staticmethod
    def _pitch_evidence(curve, drums):
        times, band = curve['times'], curve['band']
        left, right = curve['coverage']
        valid = (times >= left) & (times < right)
        pitch = curve['dominant']
        stable = abs(pitch - median_filter(pitch, size=7)) <= 1
        tonal = valid & (curve['rms'] > np.maximum(1.e-5, .014 * drums)) & stable & (
            curve['conc'] > .08) & (curve['flat'] < .026)
        tonal = median_filter(tonal, size=5) & valid
        # A sounding pitch alone cannot certify a new attack. Its band must
        # also rise above its own earlier level across neighbouring frames.
        envelope = median_filter(band, size=(3, 1))
        previous = envelope[np.maximum(0, np.arange(len(times)) - 9)]
        growth = (envelope > 1.45 * previous) & (envelope > .38 * envelope.max(axis=1, keepdims=True))
        attacks = tonal & growth.any(axis=1)
        attacks = maximum_filter1d(median_filter(attacks, size=3), size=13) & valid
        return tonal, attacks

    def rejects(self, seconds):
        return np.interp(seconds, self.times, self.blocked, left=0., right=0.) >= .5

    def has_strong_drums(self, seconds):
        return np.interp(seconds, self.times, self.strong, left=0., right=0.) >= .5

    def keeps_tail(self, seconds):
        return np.interp(seconds, self.times, self.tail, left=0., right=0.) >= .5


def direct_attacks(guitar, bindings, source_dir=None):
    records = {}
    for row in guitar.get('source_rhythm_evidence', {}).get('sources', []):
        name = row.get('source')
        if name not in AUDIO or name not in bindings or not row.get('cache'):
            continue
        path = checked_path(row['cache'])
        if not path.is_file() and source_dir:
            path = checked_path(Path(source_dir).parent / 'arrangement/features' / path.name)
        if not path.is_file():
            continue
        meta = read_json(path)
        if meta.get('source_sha256') != bindings[name]['sha256'] or meta.get('name') != name:
            raise ValueError('器乐起音缓存声源不符: ' + name)
        # v1 attacks are local file seconds (not the already-offset polyphonic grid).
        offset = bindings[name]['offset_seconds']
        records[name] = np.array([r['seconds'] + offset for r in meta['attacks']])
    return records


def _local_attacks(c, direct):
    t, rms, band = c['times'], c['rms'], c['band']
    lag = np.maximum(0, np.arange(len(t)) - 9)
    growth = np.maximum(0, band - band[lag])
    rise = growth.max(axis=1) / np.maximum(1.e-8, band.max(axis=1))
    peak = (c['flux'] + rise * .2) * np.sqrt(c['conc'])
    idx = find_peaks(peak, height=.026, distance=8)[0]
    if not len(idx):
        return []
    result = []
    for i in idx:
        stop = min(i + 13, len(t))
        stable = np.mean(abs(c['dominant'][i:stop] - np.median(c['dominant'][i:stop])) < 2)
        # A quiet, isolated tonal attack can open the gate independently of the song peak.
        tonal = (np.median(c['conc'][i:stop]) > .19 and stable >= .74 and
                 np.median(c['flat'][i:stop]) < .009)
        if direct is None:
            tonal |= (np.median(c['conc'][i:stop]) > .065 and
                      np.median(c['flat'][i:stop]) < .025 and rise[i] > .60)
        if tonal and rise[i] > .48 and rms[i:stop].max() > 1.e-5:
            result.append(float(t[i]))
    return result


def _decisions(sec, curves, observed, seeds, drum_isolation=None):
    a, b = sec['start_seconds'], sec['end_seconds']
    primary = next((curves[n] for n in AUDIO if n in curves), None)
    if primary is None:
        return [(a, b, 'allowed_onset')]
    times = a + np.arange(max(1,math.ceil((b-a)*RATE/HOP))) * (HOP/RATE)
    attacks = []
    if drum_isolation is not None:
        observed = {name: values[~drum_isolation.rejects(values)] for name, values in
                    ((name, np.asarray(times)) for name, times in observed.items())}
    for name, c in curves.items():
        direct = observed.get(name)
        if direct is not None:
            attacks.extend(float(x) for x in direct[(direct >= a) & (direct < b)])
        if name != 'bass' or len(curves) == 1 or drum_isolation is not None:
            local = _local_attacks(c, direct)
            for x in local:
                if drum_isolation is not None and drum_isolation.rejects(x):
                    continue
                independent_bass = (name == 'bass' and drum_isolation is not None and
                                    drum_isolation.has_strong_drums(x))
                if name == 'bass' and len(curves) != 1 and not independent_bass:
                    continue
                # The short-time spectrum is centred; reuse a verified direct
                # onset from the same transient when present.
                if direct is not None and np.any(abs(direct - x) < .115):
                    continue
                mix = curves.get('mix', primary)
                j = np.searchsorted(mix['times'], x)
                window = slice(j, j+12)
                if not len(mix['times'][window]):
                    attacks.append(x)
                    continue
                if (name != 'mix' and not independent_bass and np.median(mix['flat'][window]) > .007 and direct is not None
                        and np.mean(mix['rms'][window]) > 1.e-5):
                    continue
                attacks.append(x)
    # Centre an onset on its pitch-specific attack, especially when a
    # 512-sample direct detector reports it a few frames late.
    direct_times = sorted(x for name in ('accompaniment','other','mix') for x in
                          observed.get(name, ()) if a <= x < b)
    target = curves.get('other', primary)
    tt, band = target['times'], target['band']
    original = curves.get('mix', primary)
    confirmed_seed = None
    for note in sorted(seeds,key=lambda n:n.get('source_start_seconds',n.get('start_seconds',0.))):
        x = note.get('source_start_seconds',note.get('start_seconds'))
        pitch = note.get('pitch_midi', 0) - 21
        if x is None or not a <= x < b or not 0 <= pitch < 88:
            continue
        if drum_isolation is not None and drum_isolation.rejects(x):
            continue
        j = int(np.searchsorted(tt, x))
        before = band[max(0,j-15):max(1,j-4), pitch]
        after = band[j:j+13, pitch]
        if not len(after) or not len(before):
            continue
        rise = 1.-np.median(before)/max(after.max(),1.e-9)
        k = np.searchsorted(original['times'], x)
        voiced = original['flat'][k:k+12]
        near = any(abs(x-t) < .105 for t in direct_times)
        interior = direct_times and direct_times[0] <= x <= direct_times[-1]
        sustained = note.get('activation', note.get('support', 0)) >= .24
        direct_pitch = note.get('onset_activation', 0) >= .55
        independent = (rise >= .80 and note.get('onset_activation',0) >= .72 and
                       note.get('activation',0) >= .30 and after.max() >= band[j:j+13].max()*.20)
        continuation = (confirmed_seed is not None and
                        x - confirmed_seed[0] < 1.6 and abs(pitch - confirmed_seed[1]) <= 5 and
                        sustained and rise > .30)
        if (independent or continuation or (rise >= .17 and (near or interior or (len(voiced) and np.median(voiced) < .003))) or
                (interior and sustained and direct_pitch)):
            attacks.append(x)
            confirmed_seed = (x,pitch)
    # Weak sustained tonal entries can precede an onset detector's first peak.
    # Find the start of an uninterrupted low-flatness, pitched entrance.
    ct, cr = original['times'], original['rms']
    tonal = (original['flat'] < .003) & (original['conc'] > .15) & (cr > 1.e-5)
    early_tone = median_filter(tonal, 13)
    if drum_isolation is not None:
        early_tone &= ~drum_isolation.rejects(ct)
    clean = np.flatnonzero((ct >= a) & (ct < min(attacks, default=b)) & early_tone)
    if len(clean):
        attacks.append(float(ct[clean[0]]))
    attacks = sorted(x for x in attacks if a <= x < b)
    # Compare the mix to the backing at the same time. A diffuse mix gets
    # a rest unless a pitched or pulsed backing track actually contradicts it.
    c = curves.get('mix', primary)
    rms = np.maximum.reduce([np.interp(times,ch['times'],ch['rms'],left=0.,right=0.)
                             for ch in curves.values()])
    flat = np.interp(times, c['times'], c['flat'])
    conc = np.interp(times, c['times'], c['conc'])
    # Only diffuse frames use the song-relative quiet threshold. A stable
    # quiet solo retains the fixed recording floor regardless of later loudness.
    quiet = (rms < 1.e-5) | ((rms < c['song_level']*.003) & (flat > .13) & (conc < .12))
    diffuse = (flat > .065) & (conc < .16)
    state = np.zeros(len(times), dtype=np.int8)  # 0 allowed, 1 ringout, 2 rest
    if not attacks:
        state[quiet | (median_filter(diffuse.astype(np.uint8), 31) > 0)] = 2
    else:
        first = attacks[0]
        early = times < first - .004
        noise_floor = np.quantile(rms, .12)
        if np.any(early):
            e = np.flatnonzero(early)
            # Long gradual entries without a local tonal attack are background
            # when quieter than the first direct musical transient.
            after = rms[(times >= first) & (times < first+.22)]
            level = max(float(after.max()) if len(after) else 0, 1.e-6)
            diffuse_prefix = np.mean(diffuse[e] | quiet[e]) > .40
            if diffuse_prefix or np.quantile(rms[e], .8) < level * .41 or np.all(quiet[e]):
                state[e] = 2
        bounds = [*attacks, b]
        for start, stop in zip(bounds, bounds[1:]):
            if stop - start < .42:
                continue
            span = np.flatnonzero((times >= start) & (times < stop))
            if len(span) < 8:
                continue
            energy = median_filter(rms[span], 7)
            crest = max(energy[:min(25,len(span))].max(), 1.e-8)
            tail = np.arange(len(span)) >= 22
            decay = (energy < crest*.69) | (energy < max(1.e-5, noise_floor*.6))
            stable = median_filter(decay.astype(np.uint8), 17) > 0
            found = np.flatnonzero(tail & stable)
            if len(found):
                state[span[found[0]:]] = 1
            state[span[tail & quiet[span]]] = 2
        # Confirm a broadband gap only when the backing has no independent attack.
        # A sustained pitched tail stays open to the previous note until it decays.
        uncovered = diffuse.copy()
        for attack in attacks:
            lo, hi = np.searchsorted(times, [attack-.09, attack+.30])
            uncovered[lo:hi] = False
        noisy = median_filter(uncovered.astype(np.uint8), 41) > 0
        state[noisy & (state != 1)] = 2
        # Preserve an explicit transient at its source instant even if the next
        # analysis centre is several milliseconds later.
    if drum_isolation is not None:
        blocked = drum_isolation.rejects(times)
        tail = drum_isolation.keeps_tail(times)
        state[blocked & ~tail] = 2
        state[blocked & tail & (state != 2)] = 1
    names = ['allowed_onset', 'ringout', 'rest']
    boundaries = np.r_[0, 1+np.flatnonzero(np.diff(state)), len(state)]
    edges = [a]
    for k in boundaries[1:-1]:
        x = float(times[k])
        if state[k] == 0 and attacks:
            nearest = min(attacks, key=lambda t: abs(t-x))
            if abs(nearest-x) < .03:
                x = nearest
        edges.append(x)
    edges.append(b)
    return [(l, r, names[state[k]]) for l, r, k in zip(edges, edges[1:], boundaries) if l < r]


def source_candidates(shared, guitar):
    rows = list(shared.get('instrumental_melody', []))
    articulations = guitar.get('guitar_voice_plan', {}).get('articulation', {})
    for n in articulations.get('realizations', []):
        if (n.get('voice_articulation') == 'verified_repluck' and
                n.get('source_attack_seconds') is not None and n.get('role') == 'instrumental_melody'):
            rows.append({'source_start_seconds': n['source_attack_seconds'],
                         'pitch_midi': n.get('source_backbone_pitch_midi', n['pitch_midi']),
                         'verified_repluck': True})
    return rows


def _backing_activity(curves, observed, states, harmony, clock, drum_isolation=None):
    """Locate measured backing attacks and the part of each attack that still carries energy."""
    name = next((k for k in ('accompaniment','other','mix','bass') if k in curves), None)
    if not name:
        return states, [], []
    c = curves[name]
    t, band, rms = c['times'], c['band'], c['rms']
    lo, hi = states[0][0], states[-1][1]
    def attack_allowed(seconds):
        return drum_isolation is None or not drum_isolation.rejects(seconds)

    attacks = {float(x) for k,values in observed.items() if k in curves for x in values
               if lo<=x<hi and attack_allowed(x)}
    if not attacks:
        attacks.update(x for x in _local_attacks(c, None) if lo<=x<hi and attack_allowed(x))
    # A change of bass can start beneath an older, louder decaying note. Check
    # the actual new bass band before extending the next opening towards a beat.
    revised = list(states)
    pickups = []
    previous = None
    for chord in harmony:
        identity = chord.get('root_pc'), chord.get('quality'), chord.get('bass_pc')
        changed = previous != identity
        previous = identity
        tick = chord['start_tick']
        beat = clock.seconds(tick)
        if not changed or identity[2] is None or not lo<=beat<hi:
            continue
        quarter = clock.seconds(tick+480)-beat
        for i,(left,right,state) in enumerate(revised[:-1]):
            if (state != 'ringout' or not left<=beat<right or revised[i+1][2]!='allowed_onset'
                    or right-beat > min(.18,.24*quarter)):
                continue
            search = (t >= max(left,beat-min(.18,.22*quarter))) & (t <= min(right,beat+.045))
            js = np.flatnonzero(search)
            if not len(js):
                break
            pitches = [p-21 for p in range(36,61) if p%12==identity[2]]
            # The peak must persist across neighbouring frames and rise above
            # both its own pre-attack floor and the rest of the local spectrum.
            envelope = median_filter(band[:,pitches],size=(5,1))
            past = envelope[np.maximum(js-12,0)]
            actual = envelope[js]
            growing = np.any((actual > 1.7*np.maximum(past,1.e-8)) &
                             (actual > .14*band[js].max(axis=1)[:,None]),axis=1)
            loud = rms[js] > max(c['song_level']*.006,1.e-5)
            hits = js[growing & loud]
            if drum_isolation is not None:
                hits = hits[~drum_isolation.rejects(t[hits])]
            if len(hits) >= 3:
                opening = max(left,min(beat,float(t[hits[0]])))
                if not attack_allowed(opening):
                    break
                revised[i] = left,opening,state
                revised[i+1] = opening,revised[i+1][1],'allowed_onset'
                pickups.append(opening)
            break
    attacks.update(pickups)
    active = np.zeros(len(t),dtype=bool)
    for onset in sorted(attacks):
        tick = clock.tick(onset)
        quarter = clock.seconds(tick+480)-clock.seconds(tick)
        a,b = np.searchsorted(t,[onset-.045,onset+max(.15,.76*quarter)])
        peak = np.searchsorted(t,onset+.115)
        if a>=b or peak<=a:
            continue
        floor = max(1.e-5, .27*rms[a:peak].max(), .004*c['song_level'])
        active[a:b] |= rms[a:b] >= floor
    if drum_isolation is not None:
        active &= ~drum_isolation.rejects(t) | drum_isolation.keeps_tail(t)
    edges = np.flatnonzero(np.diff(np.r_[False,active,False]))
    spans = [(max(lo,t[a]),min(hi,t[min(b-1,len(t)-1)]+HOP/RATE),'texture_activity')
             for a,b in zip(edges[::2],edges[1::2])]
    return [(a,b,k) for a,b,k in revised if a<b], spans, sorted(attacks)


def lead_window(allowed, note, seconds):
    """A dedicated opening belongs to one measured attack. The ordinary grid is unchanged."""
    from accompaniment_policy import verified_motif
    sid = note['section_id']
    if verified_motif(note):
        key = note.get('polyphonic_event_id', note.get('event_id'))
        for row in allowed:
            if (row.get('motif_id') == note['motif_id'] and row['section_id'] == sid
                    and row.get('event_id') == key and row['source_start_seconds'] == seconds):
                return row
    return next((r for r in allowed if not r.get('motif_id') and r.get('section_id', sid) == sid
                 and r['start_seconds'] <= seconds < r['end_seconds']), None)


def _reopen_verified_leads(initial, vocal, verified):
    from accompaniment_policy import verified_motif
    if not verified:
        return _reopen_regular(initial, vocal, verified)
    regular, motifs = [], []
    for row in verified:
        if not isinstance(row, dict) or not row.get('motif_id'):
            regular.append(row)
        elif verified_motif(row):
            motifs.append(row)
    result = _reopen_regular(initial, vocal, regular)
    if not motifs:
        return result
    clock = SongClock(vocal)
    bars = vocal['timing'].get('measure_timeline', ())
    result.setdefault('texture_onset_intervals', deepcopy(initial['allowed_onset_intervals']))
    for note in motifs:
        sid, sec = note['section_id'], note['start_seconds']
        spans = [r for k in ('allowed_onset_intervals', 'ringout_intervals') for r in initial[k]
                 if r['section_id'] == sid]
        if not spans or not any(r['start_seconds'] - .004 <= sec <= r['end_seconds'] + .004 for r in spans):
            continue
        # Find the nearest real beat subdivision before clipping to the onset window.
        # Never move back a sixteenth to make a note fit in a fading tail.
        bounds = dict(start_tick=0, end_tick=clock.total_ticks)
        t = nearest_onset_slot(clock, sec, bars, bounds)
        if (t is None or abs(clock.tick(sec) - t) > GRID / 2 + 1.e-6
                or any(r['start_tick'] < t + GRID and t < r['end_tick'] for r in initial.get('rest_intervals', ()))):
            continue
        slot = next((r for r in spans if r['start_tick'] <= t < r['end_tick']), None)
        if slot is None:
            slot = next((r for r in spans if min(abs(clock.seconds(t) - r[k])
                         for k in ('start_seconds','end_seconds')) <= .004 + 1.e-9), None)
            if slot is None:
                continue
        current = lead_window(result['allowed_onset_intervals'], note, sec)
        if current and current['start_tick'] <= t < current['end_tick']:
            continue
        # Only this attack may use the slot. No new accompaniment interval is created.
        opening = dict(slot, start_tick=t, end_tick=t+1, start_seconds=min(clock.seconds(t),sec),
                       end_seconds=max(clock.seconds(t+1), sec+1.e-6), source_start_seconds=sec,
                       motif_id=note['motif_id'], event_id=note.get('event_id'))
        tails = []
        for r in result['ringout_intervals']:
            if r['section_id'] != sid or not r['start_tick'] <= t < r['end_tick']:
                tails.append(r)
                continue
            if r['start_tick'] < t:
                tails.append(dict(r,end_tick=t,end_seconds=clock.seconds(t)))
            if t+1 < r['end_tick']:
                tails.append(dict(r,start_tick=t+1,start_seconds=clock.seconds(t+1)))
        result['ringout_intervals'] = tails
        result.setdefault('lead_opened_intervals', []).append(opening)
        result['allowed_onset_intervals'].append(opening)
    result['allowed_onset_intervals'].sort(key=lambda r:r['start_tick'])
    result.pop('digest',None)
    result['digest'] = fingerprint(result)
    return result


def _reopen_regular(initial, vocal, verified):
    result = deepcopy(initial)
    if not verified or not result['ringout_intervals']:
        return result
    clock = SongClock(vocal)
    bars = vocal['timing'].get('measure_timeline', ())
    attacks = [(row.get('section_id'), float(row['start_seconds']), bool(row.get('rescue_verified')))
               if isinstance(row, dict) else (None, float(row), False) for row in verified]
    reopened, ringout = [], []
    for zone in result['ringout_intervals']:
        fragments = [zone]
        hits = {}
        for section_id, seconds, rescue in attacks:
            if ((section_id is None or section_id == zone['section_id'])
                    and zone['start_seconds'] <= seconds < zone['end_seconds']):
                hits[seconds] = hits.get(seconds, False) or rescue
        for seconds, rescue in sorted(hits.items()):
            if not fragments or not fragments[-1]['start_seconds'] <= seconds < fragments[-1]['end_seconds']:
                continue
            tail = fragments.pop()
            tick = clock.tick(seconds)
            # Include the closest slot on a measure-relative sixteenth grid.
            # Clip to this ringout so quantization cannot reach a protected gap.
            left = max(tail['start_tick'], math.ceil(tick - GRID / 2))
            right = min(tail['end_tick'], math.floor(tick + GRID) + 1)
            if rescue and bars:
                landing = nearest_onset_slot(clock, seconds, bars, tail)
                if landing is None or abs(tick - landing) > GRID / 2:
                    fragments.append(tail)
                    continue
                left, right = landing, min(tail['end_tick'], landing + GRID)
            stop = min(tail['end_seconds'], clock.seconds(right))
            if right <= left or stop <= seconds:
                fragments.append(tail)
                continue
            if tail['start_tick'] < left:
                ringout.append(dict(tail, end_seconds=seconds, end_tick=left))
            reopened.append(dict(tail, start_seconds=seconds, end_seconds=stop,
                                 start_tick=left, end_tick=right))
            if right < tail['end_tick']:
                fragments.append(dict(tail, start_seconds=stop, start_tick=right))
        ringout.extend(fragments)
    if reopened:
        result.setdefault('texture_onset_intervals',result['allowed_onset_intervals'])
        result['lead_opened_intervals'] = reopened
        merged = []
        for row in sorted([*result['texture_onset_intervals'], *reopened],
                          key=lambda r: (r['section_id'], r['start_tick'], r['start_seconds'])):
            if (merged and merged[-1]['section_id'] == row['section_id'] and
                    (merged[-1]['end_tick'] >= row['start_tick'] or
                     merged[-1]['end_seconds'] >= row['start_seconds'] - 1.e-6)):
                prev = merged[-1]
                prev.update(start_seconds=min(prev['start_seconds'], row['start_seconds']),
                            end_seconds=max(prev['end_seconds'], row['end_seconds']),
                            end_tick=max(prev['end_tick'], row['end_tick']))
            else:
                merged.append(dict(row))
        result['allowed_onset_intervals'] = sorted(merged, key=lambda row: row['start_tick'])
        result['ringout_intervals'] = ringout
        result.pop('digest', None)
        result['digest'] = fingerprint(result)
    return result


def build_entry_gate(shared, vocal, guitar, sources=None, *, source_dir=None,
                     verified_lead_attacks=None, initial_gate=None):
    if verified_lead_attacks is not None:
        if initial_gate is None:
            initial_gate = build_entry_gate(shared, vocal, guitar, sources, source_dir=source_dir)
        return _reopen_verified_leads(initial_gate, vocal, verified_lead_attacks)
    bindings = resolve_sources(shared, sources, source_dir)
    result = {'version': 3, 'source_bindings': bindings, 'allowed_onset_intervals': [],
              'ringout_intervals': [], 'rest_intervals': [], 'texture_activity_intervals': [],
              'texture_attacks': [], 'texture_onset_intervals': []}
    if not shared.get('sections') or 'timing' not in vocal:
        result['digest'] = fingerprint(result)
        return result
    clock = SongClock(vocal)
    observed = direct_attacks(guitar, bindings, source_dir)
    protected = []
    for n in vocal.get('quantized_notes', []):
        if n.get('lyric_index') is not None:
            protected.append((min(n.get('start_seconds', math.inf), clock.seconds(n['start_tick'])),
                              max(n.get('end_seconds', -math.inf), clock.seconds(n['end_tick']))))
    for sec in instrument_sections(shared, clock):
        a, b = sec['start_seconds'], sec['end_seconds']
        if a >= b:
            continue
        curves = {name: c for name in AUDIO if name in bindings
                  and (c := features(bindings[name], a, b)) is not None}
        drum_isolation = None
        if 'other' in curves and 'drums' in bindings:
            drums = _drum_rms(bindings['drums'], a, b)
            if drums is not None:
                drum_isolation = _DrumIsolation(curves['other'], curves.get('bass'), drums)
        states = _decisions(sec, curves, observed, source_candidates(shared,guitar), drum_isolation)
        states, activity, attacks = _backing_activity(curves, observed, states, guitar.get('readable_harmony', ()),
                                                      clock, drum_isolation)
        result['texture_attacks'].extend(round(s,6) for s in attacks)
        for begin, end, state in [*states,*activity]:
            pieces = [(begin, end)]
            for l, r in protected:
                if r <= begin or l >= end:
                    continue
                pieces = [frag for x,y in pieces for frag in ((x,min(l,y)),(max(r,x),y))
                          if frag[0] < frag[1]]
            for x, y in pieces:
                # Source measurements carry FFT-frame uncertainty. Align an edge
                # within 3ms of a grid point exactly once, on both adjacent states.
                def boundary(t):
                    tick = clock.tick(t)
                    grid = round(tick / GRID) * GRID
                    return grid if abs(clock.seconds(grid) - t) <= .003 else math.ceil(tick-1.e-7)
                left = sec['start_tick'] if x == a else max(sec['start_tick'], boundary(x))
                right = sec['end_tick'] if y == b else min(sec['end_tick'], boundary(y))
                if right <= left:
                    continue
                result[state+'_intervals'].append(dict(section=sec['kind'], section_id=sec['section_id'],
                    start_seconds=round(x,6), end_seconds=round(y,6), start_tick=left, end_tick=right))
                # 没有主音重开尾响时，也要独立保存实测的伴奏起音窗口。
                if state == 'allowed_onset':
                    result['texture_onset_intervals'].append(dict(result[state+'_intervals'][-1]))
    result['digest'] = fingerprint(result)
    return result
