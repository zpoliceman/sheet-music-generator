"""Decide which unresolved musical choices warrant a listener's time."""
from collections import Counter

CRITICAL_IMPACTS = {'measure_boundary','downbeat','phrase_accent','section_key','missing_phrase','playback_order'}


def _single_semitone(card):
    if card.get('f', card.get('topic')) != '旋律细节':
        return False
    variants = card.get('variants') or {}
    if 'A' in variants and 'B' in variants:
        left, right = variants['A'], variants['B']
        if len(left) != len(right):
            return False
        changes = []
        for a, b in zip(left, right):
            if a[:2] != b[:2] or a[3:] != b[3:]:
                return False
            if a[2] != b[2]:
                changes.append(abs(a[2] - b[2]))
        return changes == [1]
    pair = card.get('alternates', [])
    return len(pair) == 2 and all(type(p) is int for p in pair) and abs(pair[0]-pair[1]) == 1


def _triad_seventh(card):
    if card.get('f', card.get('topic')) != '和弦性质':
        return False
    variants = card.get('variants') or {}
    if 'A' in variants and 'B' in variants:
        a, b = (Counter(tuple(n) for n in variants[k]) for k in ('A', 'B'))
        if len(a) > len(b):
            a, b = b, a
        added = list((b-a).elements())
        if a-b or len(added) != 1:
            return False
        t, end, p, instrument = added[0]
        pcs = {n[2] % 12 for n in a if n[0] == t and n[1] == end and n[3] == instrument}
        return any({root,(root+third)%12,(root+7)%12} == pcs and (p-root)%12 in (10,11)
                   for root in pcs for third in (3,4))
    pair = card.get('alternates', [])
    if len(pair) != 2 or not all(isinstance(name,str) for name in pair):
        return False
    for triad,seventh in (pair,pair[::-1]):
        base,sep,bass = triad.partition('/')
        # Also recognize the old display labels which appended "7" after the slash bass.
        if any(seventh in (base+suffix+sep+bass,triad+suffix) for suffix in ('7','maj7')):
            return True
    return False


def listening_disposition(card):
    """Technical review can stay open after the listener queue has closed."""
    if _triad_seventh(card):
        return 'program', '原伴奏的同根三和弦或七和弦，由和声识别与既有选法决定'
    if _single_semitone(card):
        return 'program', '局部半音由识别音高、当地调性及稳定离调证据决定'
    review = card.get('reviewEvidence') or {}
    if review.get('impact') not in CRITICAL_IMPACTS:
        return 'internal', '尚无会改变小节、重音、完整唱句或演奏顺序的未决方案'
    if (review.get('recording') != 'inconclusive' or
            review.get('repeated_pass') not in ('inconclusive','no_comparable_pass') or
            review.get('prior_answers') != 'unresolved' or
            len({str(x) for x in review.get('outcomes',[]) if x}) < 2):
        return 'internal', '先核对原唱、可比唱段和旧答复，列出仍有实质差异的两种结果'
    return 'ask', '关键位置仍有两种无法排除的结果'


def require_listener_batch(cards):
    if not cards:
        raise ValueError('没有需要用户判断的关键问题，无须生成听审页')
    for card in cards:
        disposition, reason = listening_disposition(card)
        if disposition != 'ask':
            raise ValueError(f"{card.get('id','?')} 不进入用户听审。{reason}")
