"""Protocol 9 shared evidence and foreground admission."""
from bisect import bisect_right
from collections import defaultdict
from copy import deepcopy

import accompaniment_plan_v311 as previous
from accompaniment_observations_v38 import US, sealed
from accompaniment_observations_v311 import HIGH_MIDI, LOW_MIDI, bar_contours
from accompaniment_plan_v310 import onset_clusters
from accompaniment_plan_v39 import ATTACK_US, BACKGROUND, event_rows, original_candidate
from accompaniment_policy import shared_plan_version_for

VERSION = shared_plan_version_for(9)
HARMONIC_STEPS = (12, 19, 24, 28, 31, 34, 36)
MELODIC_STEP = 7
IR_VOICES = ('lead_voice', 'inner_voices')


def build(vocal, shared, record, full, *, recover_harmonic=True):
    base = previous.build(vocal, shared, record, full, recover_harmonic=recover_harmonic)
    from default_guitar_song_plan import _features
    from default_guitar_song_plan_v21 import RULES

    metrics = {row['measure']: row for row in record['acoustic_v311'].get('bar_metrics', ())}
    for bar in base['bars']:
        level = _features([dict(bar, full=True)], shared, vocal)
        measured = metrics.get(bar['measure'], {})
        drum_db, acc_db = measured.get('drum_rms_db'), measured.get('acc_rms_db')
        drums = level['drum_rms'] >= RULES['strong_drum_rms'] and level['drum_ratio'] >= RULES['strong_drum_ratio']
        bar['strong_drums'] = drums or (
            drum_db is not None and acc_db is not None
            and 10 ** (drum_db / 20) >= RULES['strong_drum_rms']
            and 10 ** ((drum_db - acc_db) / 10) >= RULES['strong_drum_ratio'])
    return sealed(**dict({k: v for k, v in base.items() if k != 'digest'},
                         version=VERSION, verification_timing=deepcopy(vocal['timing'])))


def foreground_ir_sources(ir, wanted):
    return {ref: dict(family=n.get('family', 'other'), pitch_midi=n['pitch_midi'],
                      source_start_us=round(n['start_seconds'] * US), source_end_us=round(n['end_seconds'] * US))
            for voice in IR_VOICES for n in ir.get(voice, ())
            if (ref := f"{voice}/{n['event_id']}") in wanted}


def validate_foreground_sources(plan, record, ir=None):
    accepted = set(plan['attacks']) | {r['id'] for r in record['events'] if r.get('verified_attack') is True}
    changes = {r['id']: r for r in plan.get('resolved_events', ())}
    suppressed = set(plan.get('superseded_events', ()))
    observations = {f"observation/{r['id']}": dict(r, **changes.get(r['id'], {})) for r in record['events']
                    if r['id'] not in suppressed}
    approved = [n for p in plan['foreground_phrases'] for n in p['events']]
    rejected = plan.get('foreground_rejections')
    bound = plan.get('foreground_ir_sources')
    if not isinstance(rejected, list) or not isinstance(bound, dict):
        raise ValueError('协议 9 缺少前景来源表或拒绝记录')
    refs = [r.get('source_ref') for r in approved + rejected]
    if any(not isinstance(r, str) for r in refs) or len(set(refs)) != len(refs):
        raise ValueError('协议 9 前景引用重复，或同时获准和拒绝')
    ir_refs = {r for r in refs if r.split('/', 1)[0] in IR_VOICES}
    if ir_refs != bound.keys() or ir is not None and foreground_ir_sources(ir, ir_refs) != bound:
        raise ValueError('协议 9 前景引用与绑定的声部事件不符')
    for n in approved + rejected:
        ref = n['source_ref']
        raw = observations.get(ref)
        expected = (dict(family=raw['family'], pitch_midi=raw['pitch'], source_start_us=raw['start_us'],
                         source_end_us=raw['end_us']) if raw else bound.get(ref))
        if (not expected or any(n.get(k) != expected.get(k) for k in ('family','pitch_midi','source_start_us'))
                or 'source_end_us' in n and n['source_end_us'] != expected.get('source_end_us')
                or raw and n.get('verified_attack') and raw['id'] not in accepted):
            raise ValueError('协议 9 前景事件的音高、来源或起音证据不符')
    if any(r.get('reason') not in ('short_pad', 'missing_attack', 'coupled_harmonic', 'unverified_sustain') for r in rejected):
        raise ValueError('协议 9 前景筛选原因不符')
    for phrase in plan['foreground_phrases']:
        line = phrase['events']
        if (not line or not line[0].get('verified_attack')
                or len(line) == 1 and not ForegroundEvidence.single(line[0])
                or len(line) > 1 and not any(0 < abs(a['pitch_midi']-b['pitch_midi']) <= MELODIC_STEP
                                            for a, b in zip(line, line[1:]))):
            raise ValueError('协议 9 前景乐句缺少独立起音')


def validate_plan(plan, record, features, vocal=None, *, ir=None):
    previous.validate_plan(plan, record, features, vocal)
    validate_foreground_sources(plan, record, ir)
    if any(type(b.get('strong_drums')) is not bool for b in plan['bars']):
        raise ValueError('协议 9 缺少鼓组或前景筛选的观测绑定')


def local_guitar_picking(bar, detail=None):
    backing = bar.get('guitar_backing', {})
    if (bar.get('confirmed_strum') or bar.get('strong_drums') or (detail or {}).get('strong_drums')
            or (backing.get('non_pad_coverage') or 0) < .55
            or backing.get('cluster_count', 0) < 4 or backing.get('beat_span', 0) < .50):
        return False
    leader = bar.get('leader')
    # The local attacks suffice for a guitar-led bar. Under a sustained layer,
    # require the shared plan's evidence of continuous picking.
    return leader == 'guitar' or (leader in BACKGROUND and backing.get('continuous_picking', False))


def piano_texture(bar, *, weak=False):
    routes = bar.get('routes', {})
    backing = bar.get('guitar_backing', {})
    return (bar.get('leader') == 'piano' and routes.get('guitar', {}).get('mode') == 'cross_adapt'
            and (routes.get('piano', {}).get('coverage') or 0) >= (.72 if weak else .80)
            and (routes['guitar'].get('coverage') or 0) <= (.20 if weak else .15)
            and not (bar.get('confirmed_strum') or bar.get('strong_drums') or backing.get('continuous_picking')))


def piano_keys(snapshot, clock, gate):
    """Take only measured piano strikes through the original keyboard extractor."""
    from piano_original_v38 import _piano_alignments, _piano_restarts, extract_keys

    plan = snapshot['plan']
    accepted = set(plan['attacks'])
    rows = [piano for row in event_rows(snapshot, clock) if row['id'] in accepted
            and (piano := original_candidate(row, 'piano', clock)) is not None
            and (row['family'] == 'piano' or len(set(piano['views'])) >= 2 and piano['rise_db'] >= 2.5)]
    keys, _ = extract_keys(rows, clock, plan['bars'], gate['timeline_v38'], accepted,
                           precision_gate=gate, piano_alignments=_piano_alignments(plan),
                           piano_restarts=_piano_restarts(snapshot))
    return keys


def piano_clusters(rows):
    return onset_clusters(rows, width=42_000)


def foreground_accompaniment(leads, snapshot, clock):
    """Supply each sustained foreground tone with measured lower accompaniment attacks."""
    shared = snapshot['plan']
    attacks = set(shared['attacks']) - set(shared.get('replaced_noisy_ids', ()))
    lower = [r for r in event_rows(snapshot, clock) if r['id'] in attacks and r['family'] in ('bass', 'guitar', 'piano')]
    for lead in leads:
        if not lead.get('foreground_id') or lead['end_tick'] - lead['start_tick'] <= 480:
            continue
        slots = {}
        for r in lower:
            t, p = r['start_tick'], r['pitch']
            if lead['start_tick'] < t < lead['end_tick'] and p <= lead['source_request_pitch_midi'] - 5:
                phase = round(t / 120)
                slots[phase] = min(p, slots.get(phase, p))
        lead['foreground_bass_pitches'] = list(slots.values())


class ForegroundEvidence:
    """Qualify attacks and measured envelopes before they can change a shared route."""

    def __init__(self, rows, acoustic, accepted):
        self.accepted = set(accepted)
        self.by_pitch = defaultdict(list)
        for r in rows:
            self.by_pitch[r['pitch']].append(r)
        self.rejected = {}
        matrices = bar_contours(acoustic)
        self.slices = [(a, z, matrix[:, i])
                       for bar in acoustic.get('bar_metrics', ())
                       if (matrix := matrices.get(bar['measure'])) is not None
                       for i, (a, z) in enumerate(zip(bar.get('slice_edges_us', ()),
                                                      bar.get('slice_edges_us', ())[1:]))]
        self.slice_ends = [z for _, z, _ in self.slices]

    def ir_row(self, row, note):
        for field in ('band_db', 'level_db', 'rise_db', 'contrast_db', 'sustain_db',
                      'onset_strength', 'relative_peak', 'velocity', 'voice_weight'):
            if field in note:
                row[field] = note[field]
        nearby = [r for r in self.by_pitch[row['pitch']] if r['family'] == row['family']
                  and abs(r['start_us'] - row['start_us']) <= ATTACK_US]
        if nearby:
            r = min(nearby, key=lambda n: abs(n['start_us'] - row['start_us']))
            for field in ('id', 'views', 'band_db', 'level_db', 'rise_db', 'contrast_db', 'sustain_db'):
                if field in r:
                    row[field] = r[field]
            if row['family'] in BACKGROUND:
                row['verified'] = r['id'] in self.accepted
        return row

    def _reject(self, n, reason):
        self.rejected[n['ref']] = dict(source_ref=n['ref'], family=n['family'], pitch_midi=n['pitch'],
                                       source_start_us=n['start_us'], reason=reason)

    def reject_short_pad(self, n):
        if n['family'] in BACKGROUND:
            self._reject(n, 'short_pad')

    def _covered_by_harmonics(self, row):
        a, z = row['start_us'], row['end_us']
        for delta in HARMONIC_STEPS:
            low = self.by_pitch.get(row['pitch'] - delta, ())
            spans = sorted((max(a, n['start_us'] - ATTACK_US), min(z, n['end_us'] + ATTACK_US))
                           for n in low if n['start_us'] <= a + ATTACK_US or n['id'] in self.accepted
                           if n.get('band_db', -120.) > -85 and n.get('contrast_db', 0.) >= 2
                           if n['start_us'] - ATTACK_US < z and a < n['end_us'] + ATTACK_US)
            covered, end = 0, a
            for start, stop in spans:
                covered += max(0, stop - max(start, end))
                end = max(end, stop)
            if covered >= .70 * (z - a):
                return True
        return False

    def _full_envelope(self, row):
        pitch = row['pitch']
        if not LOW_MIDI < pitch < HIGH_MIDI:
            return False
        a, z = row['start_us'], row['end_us']
        i = bisect_right(self.slice_ends, a)
        pos = pitch - LOW_MIDI
        measured = audible = late = 0
        late_start = a + (z - a) * 2 / 3
        for lo, hi, db in self.slices[i:]:
            if lo >= z:
                break
            duration = min(hi, z) - max(lo, a)
            measured += duration
            neighbors = (int(db[pos - 1]) + int(db[pos + 1])) / 2
            if db[pos] > -85 and db[pos] - neighbors >= 3:
                audible += duration
                late += max(0, min(hi, z) - max(lo, late_start))
        return measured >= .9 * (z - a) and audible >= .6 * (z - a) and late >= .18 * (z - a)

    @staticmethod
    def single(note):
        return (note.get('verified_attack') is True and len(set(note.get('views', ()))) >= 2
                and (note.get('rise_db', 0) >= 3.0 or note.get('rise', 0) >= .5)
                and note.get('contrast_db', 0) >= 4.5 and note.get('band_db', -120) > -65)

    def candidate(self, n):
        attack = n.get('id') in self.accepted or n.get('verified') is True or n.get('verified_attack') is True
        rise = n.get('rise_db', 0.)
        contrast = n.get('contrast_db', 0.)
        band = n.get('band_db', -120.)
        views = list(dict.fromkeys(n.get('views', ())))
        strength = min(1., max(0., rise / 18, n.get('rise', 0.)))
        peak = min(1., max(0., (band + 85) / 45))
        proof = dict(verified_attack=attack, views=views, rise_db=rise, rise=n.get('rise', 0.),
                     contrast_db=contrast, band_db=band,
                     onset_strength=n.get('onset_strength', strength),
                     relative_peak=n.get('relative_peak', peak),
                     voice_weight=n.get('voice_weight', min(1., (len(views) + 1) / 5)),
                     velocity=n.get('velocity', round(48 + 35 * strength + 15 * peak)))
        # A weak continuation needs a distinct, sustained pitch band. The line
        # assembler will only append it after an independently attacked note.
        weak = (len(views) >= 2 and contrast >= 5 and band > -78
                and n.get('sustain_db', -120) > -85)
        pad = n['family'] in BACKGROUND
        if not (attack or weak) or pad and not (self.single(proof) if attack else weak):
            self._reject(n, 'missing_attack')
        elif (pad or not attack or contrast < 4.5) and self._covered_by_harmonics(n):
            self._reject(n, 'coupled_harmonic')
        elif pad and not self._full_envelope(n):
            self._reject(n, 'unverified_sustain')
        else:
            return proof

    @staticmethod
    def attach(line, neighbors, attacks, sung, gate):
        occupied = [(n['start_tick'], n['end_tick']) for n in attacks]
        blocked = [*sung, *((w['start_tick'], w['end_tick']) for w in gate['timeline_v38']
                            if w['state'] != 'active')]
        for weak in sorted(neighbors, key=lambda n: n['start_tick']):
            a, z = weak['start_tick'], weak['end_tick']
            for i in range(len(line) - 1, -1, -1):
                anchor = line[i]
                stop = anchor['end_tick']
                if not 0 <= a - stop <= 120:
                    continue
                if (weak['family'] == anchor['family'] and weak['separation'] >= 14
                        and 0 < abs(weak['pitch_midi'] - anchor['pitch_midi']) <= MELODIC_STEP
                        and (i + 1 == len(line) or 0 <= line[i + 1]['start_tick'] - z <= 480)
                        and not any(x < z and stop < y for x, y in (*occupied, *blocked))):
                    line.insert(i + 1, weak)
                break

    def rejections(self, phrases):
        kept = {n['source_ref'] for p in phrases for n in p['events']}
        return [r for ref, r in self.rejected.items() if ref not in kept]


def rejected_foreground(note, gate):
    """Match rejected front-line candidates before protecting or realizing the IR."""
    ref = note.get('source_ref')
    event_id = note.get('polyphonic_event_id')
    if event_id is None:
        event_id = note.get('event_id')
    if ref is None and event_id is not None:
        ref = f'lead_voice/{event_id}'
    rejected = gate.get('foreground_rejections', ())
    if ref is not None:
        return any(r['source_ref'] == ref for r in rejected)
    sec = note.get('source_start_seconds', note.get('start_seconds'))
    if sec is None:
        return False
    pitch = note.get('pitch_midi')
    return any(pitch == r['pitch_midi'] and note.get('family', r['family']) == r['family']
               and abs(sec * US - r['source_start_us']) <= ATTACK_US for r in rejected)
