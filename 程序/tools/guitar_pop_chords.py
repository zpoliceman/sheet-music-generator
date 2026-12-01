"""Rank guitar grips using the 80-song, capo-relative fingering survey."""
from bisect import bisect_right
from collections import Counter
import json
from pathlib import Path

from accompaniment_analysis import CHORD_TYPES
from guitar_capo import capo_at

TABLE = json.loads((Path(__file__).parent / 'data/guitar_pop_chord_counts.json').read_bytes())
ROOTS = TABLE['roots']
COUNTS = TABLE['counts']
COLOURS = {'sus2': 2, 'sus4': 5, 'add9': 2, 'madd9': 2}
THIRDS = {'': 4, 'm': 3, '7': 10, 'maj7': 11, 'm7': 10}
MAJOR = {0,2,4,5,7,9,11}


def count(root, quality, capo):
    return COUNTS.get(ROOTS[(root-capo) % 12] + quality, 0)


def tones(root, quality):
    return {(root + step) % 12 for step in CHORD_TYPES[quality]}


class SpanIndex:
    """Index nondecreasing starts, including held notes starting before the interval."""
    def __init__(self, rows):
        self.rows = sorted(rows, key=lambda row: row['start_tick'])
        self.starts = [row['start_tick'] for row in self.rows]
        self.ends = []
        for row in self.rows:
            self.ends.append(max(row['end_tick'], self.ends[-1] if self.ends else 0))

    def between(self, start, end):
        from bisect import bisect_left
        return (r for r in self.rows[bisect_right(self.ends,start):bisect_left(self.starts,end)]
                if r['end_tick'] > start)


class ChordPolicy:
    def __init__(self, project):
        self.shared = project['shared_analysis']
        v = project['accepted_vocal_project']
        self.guitar = project['arrangements']['guitar']
        notes = [n for n in v['quantized_notes'] if n.get('pitch_midi') is not None
                 and not n.get('grace') and n.get('lyric_index') is not None
                 and n['end_tick'] > n['start_tick']]
        notes += [n for n in self.guitar['notes'] if n.get('role') in ('instrumental_melody','countermelody')
                  and n.get('pitch_midi') is not None]
        self.melody = SpanIndex(notes)
        self.windows = SpanIndex(self.shared.get('harmony_windows', []))

    def select(self, start, end, root, quality, bass, capo, next_chord=None):
        n = count(root,quality,capo)
        if n >= 20:
            return root,quality,bass,{'reason':'常用指法','count':n}
        active = list(self.windows.between(start,end))
        local_key = next((w['key'] for w in active if w.get('key')), {})
        chroma = [0.] * 12
        bass_chroma = [0.] * 12
        total = 0
        for w in active:
            duration = min(end,w['end_tick']) - max(start,w['start_tick'])
            total += duration
            for i in range(12):
                chroma[i] += duration * (w.get('harmonic_mid_chroma') or w.get('chroma') or [0]*12)[i]
                bass_chroma[i] += duration * (w.get('bass_chroma') or [0]*12)[i]
        if total:
            chroma = [value/total for value in chroma]
            bass_chroma = [value/total for value in bass_chroma]
        phrase = list(self.melody.between(start,end))
        def signature(pc):
            # One long, audible note, or two separate substantial attacks. Very short
            # chord windows alone can never make a passing note a characteristic tone.
            spans = [(max(start,n['start_tick']),min(end,n['end_tick'])) for n in phrase
                     if n['pitch_midi'] % 12 == pc]
            heard = {a:max(b for c,b in spans if c==a)-a for a,_ in spans}
            lengths = sorted(heard.values(),reverse=True)
            return bool(lengths and (lengths[0] >= max(240,min(480,(end-start)*.45))
                        or sum(x>=160 for x in lengths)>=2))
        raw = tones(root,quality)
        def supported(pc):
            return chroma[pc] >= .065 and chroma[pc] >= max(chroma,default=0)*.17
        if quality in COLOURS:
            color = (root+COLOURS[quality])%12
            # A suspension actually resolves by step into the next harmony. For an
            # added ninth, also require the underlying third to be heard.
            third = 3 if quality=='madd9' else 4
            base_count = max(count(root,q,capo) for q in (['','m'] if quality.startswith('sus') else ['m' if third==3 else '']))
            ends=[n['end_tick'] for n in phrase if n['pitch_midi']%12==color]
            upcoming=[n for n in self.melody.between(end,end+480)
                      if end-30<=n['start_tick']<=end+240 and n['end_tick']-n['start_tick']>=120]
            # Inspect the next melodic attack after the actual colour tone. Coincidental
            # scale steps elsewhere in the following beat do not establish a resolution.
            resolution=False
            if ends and upcoming and next_chord and next_chord!=(root,quality):
                last=max(ends)
                next_tick=min(n['start_tick'] for n in upcoming if n['start_tick']>=last-30) if any(
                    n['start_tick']>=last-30 for n in upcoming) else None
                if next_tick is not None and -30<=next_tick-last<=120:
                    goals=tones(*next_chord)
                    if quality.startswith('sus') and next_chord[0]==root:
                        goals &= {(root+i)%12 for i in (0,3,4)}
                    resolution=any(n['start_tick']==next_tick and n['pitch_midi']%12 in goals
                                   and (n['pitch_midi']-color)%12 in (1,2,10,11) for n in upcoming)
            if (base_count and signature(color) and supported(color) and resolution and
                (quality.startswith('sus') or supported((root+third)%12))):
                return root,quality,bass,dict(reason='旋律持续色彩音，伴奏支持，随后级进解决',melody_pc=color,
                                             next=list(next_chord),support=round(chroma[color],3))
        elif 0<n<8:
            feature=(root+THIRDS[quality])%12
            if signature(feature) and supported(feature) and (supported(root) or bass_chroma[root]>=.24):
                return root,quality,bass,dict(reason='低频指法有持续或重复的特征旋律音及原伴奏支持',
                                             count=n,melody_pc=feature,support=round(chroma[feature],3))
        # Prefer the same harmony. A lower tier cannot win by frequency alone;
        # related alternatives must share at least two chord tones. Preserve a
        # documented inversion whenever its bass belongs to the substitute.
        candidates=[]
        for r in range(12):
            for q in ('','m','m7','7','maj7'):
                popularity=count(r,q,capo)
                if popularity<8:continue
                pcs=tones(r,q)
                if r!=root and (len(raw&pcs)<2 or (q not in ('','m'))):continue
                if q not in ('','m') and q!=quality:continue
                if q not in ('','m') and r!=root:continue
                # Do not invert a major/minor third solely to keep a root label.
                wrong_third=bool((raw & tones(root,'m') - tones(root,'')) and r==root and 4 in CHORD_TYPES[q]
                           or (raw & tones(root,'') - tones(root,'m')) and r==root and 3 in CHORD_TYPES[q])
                overlap=sum(chroma[i] for i in pcs)
                weight=(1.65*(r==root) + 1.65*len(raw&pcs)/len(raw|pcs) + 2.5*overlap
                    + .60*(bass in pcs) + .52*(popularity>=20) - 2.4*wrong_third
                    + .28*(q==quality and r==root) + .10*min(popularity,69)/69)
                if local_key.get('mode')=='major':
                    weight+=.32*sum((i-local_key['tonic_pc'])%12 in MAJOR for i in pcs)/len(pcs)
                if q in ('7','maj7','m7'):
                    pc=(r+CHORD_TYPES[q][-1])%12
                    if not (signature(pc) or supported(pc)):weight-=.95
                if r!=root and (root in pcs and bass==root):weight+=.23
                low=bass if bass in pcs else r
                candidates.append((weight,r,q,low))
        if not candidates:
            raise ValueError('找不到有共同和弦音的已统计指法')
        _,r,q,low=max(candidates)
        return r,q,low,dict(reason='按原和弦共同音、低音、当地调性和伴奏选指法',count=count(r,q,capo))


def split_capo_spans(rows, guitar, clock=None):
    """A held sounding chord may need different fingering decisions on the two sides."""
    cuts=[s['start_tick'] for s in guitar.get('configuration',{}).get('capo_segments',[])
          if s['start_tick']>0 and capo_at(guitar,s['start_tick']-1)!=capo_at(guitar,s['start_tick'])]
    result=[]
    for row in rows:
        points=[row['start_tick'],*(t for t in cuts if row['start_tick']<t<row['end_tick']),row['end_tick']]
        if len(points)==2:
            result.append(row)
            continue
        for a,b in zip(points,points[1:]):
            part={**row,'start_tick':a,'end_tick':b}
            if a!=row['start_tick'] and 'id' in part:
                part['id']=f"{row['id']}.capo{a}"
            if clock is not None:
                for field,t in (('start_seconds',a),('end_seconds',b)):
                    if field in part:part[field]=clock.seconds(t)
            result.append(part)
    return result


def select_progression(project, harmony):
    """Apply to a guitar-only progression; recognition evidence is read-only."""
    from accompaniment_analysis import chord_name
    policy=ChordPolicy(project)
    if policy.guitar.get('configuration',{}).get('capo_segments'):
        from accompaniment_analysis import SongClock
        harmony=split_capo_spans(harmony,policy.guitar,SongClock(project['accepted_vocal_project']))
    result=[]
    for i,h in enumerate(harmony):
        if h.get('root_pc') is None or h.get('name')=='N.C.':
            result.append(h);continue
        nxt=harmony[i+1] if i+1<len(harmony) else {}
        following=(nxt['root_pc'],nxt['quality']) if nxt.get('root_pc') is not None and nxt.get('name')!='N.C.' and nxt.get('quality') in CHORD_TYPES and nxt['start_tick']==h['end_tick'] else None
        root,q,bass,evidence=policy.select(h['start_tick'],h['end_tick'],h['root_pc'],h['quality'],h['bass_pc'],
                                          capo_at(policy.guitar,h['start_tick']),following)
        result.append({**h,'root_pc':root,'quality':q,'bass_pc':bass,'identity':[root,q,bass],
                       'functional_root':(root-h.get('key',{}).get('tonic_pc',root))%12,
                       'bass_is_inversion':root!=bass,'pitch_classes':[(root+i)%12 for i in CHORD_TYPES[q]],
                       'name':chord_name(root,q,bass,h.get('key',{})),'pop_chord_choice':evidence})
    return result
