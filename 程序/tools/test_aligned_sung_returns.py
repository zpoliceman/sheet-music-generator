"""A late/early lyric does not create a different guitar part for a whole line."""
import copy
import unittest

from aligned_sung_returns import aligned_returns, bar_agreement
from sung_phrase_returns import features, sung_lines
from test_sung_phrase_print import recorded_pair


def phrase_fixture():
    project,bars=recorded_pair()
    vocal=project['accepted_vocal_project']
    chars=[]
    for note in vocal['quantized_notes']:
        i=note['line_index']
        beat=(note['start_tick']-i*1920)//480
        note['lyric_index']=len(chars)
        chars.append(dict(index=len(chars),line_index=i,text=chr(0x4e00+4*(i%6)+beat)))
        if 6<=i<12 and beat==0:
            note['start_tick']-=660
        if i==8 and beat==2:
            note['end_tick']+=180
    vocal['lyrics']['characters']=chars
    return project,bars


def choices(p,bars):
    return aligned_returns(p,bars,sung_lines(p['accepted_vocal_project']),features(p,bars))


class WholeSyllableTests(unittest.TestCase):
    def test_recover_phrase_from_the_remaining_syllables(self):
        p,bars=phrase_fixture()
        original=copy.deepcopy(p)
        matches=choices(p,bars)
        self.assertTrue(any(c['second']-c['first']==6 and c['length']>=5 and
                            c['phrase_reuse_assessment']['guitar_source']=='first_performance' for c in matches))
        self.assertEqual(original,p)

    def test_words_alone_cannot_override_a_different_accompaniment(self):
        for change in ('progression','picking','modulation'):
            with self.subTest(change=change):
                p,bars=phrase_fixture()
                g=p['arrangements']['guitar']
                if change=='progression':
                    for chord in g['readable_harmony'][6:]:chord['root_pc']=(chord['root_pc']+1)%12
                if change=='picking':
                    g['notes']=[n for n in g['notes'] if n['start_tick']<6*1920 or n['start_tick']%1920==0]
                if change=='modulation':
                    p['accepted_vocal_project']['notation']['key_segments']=[dict(start_tick=0,key='C'),dict(start_tick=6*1920,key='Db')]
                self.assertFalse(any(c['second']-c['first']==6 for c in choices(p,bars)))

    def test_independent_guitar_figure_is_preserved(self):
        g=((0,0,5,5),frozenset((0,480)),False,())
        with_fill=(*g[:3],((480,240,64),(720,240,67)))
        self.assertTrue(bar_agreement(g,with_fill)[3])

    def test_two_or_three_bars_do_not_form_a_new_return(self):
        p,bars=phrase_fixture()
        self.assertEqual(choices(p,bars[:3]),[])
