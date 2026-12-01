"""Regression cases for sending only unresolved, high-impact choices to the listener."""
import unittest
from listening_priority import listening_disposition, require_listener_batch
from tonal_rhythm_prior import source_key_at, strict_chromatic_evidence

class ListeningPriorityTests(unittest.TestCase):
    def setUp(self):
        self.evidence = {'impact':'downbeat','recording':'inconclusive','repeated_pass':'no_comparable_pass',
                         'prior_answers':'unresolved','outcomes':['第一拍落在前一个字','第一拍落在后一个字']}

    def test_critical_and_resolved(self):
        card={'id':'case','topic':'节拍','reviewEvidence':self.evidence}
        require_listener_batch([card])
        for field,value in [('recording','identified'),('prior_answers','settled'),('outcomes',['same','same'])]:
            self.assertEqual(listening_disposition(dict(card,reviewEvidence={**self.evidence,field:value}))[0],'internal')

    def test_chord_and_pitch_never_leak_as_urgent(self):
        for c in [{'f':'和弦性质','alternates':['Dm','Dm7']},{'f':'和弦性质','alternates':['Eb/Bb','Ebmaj7/Bb']},
                  {'f':'旋律细节','alternates':[67,68]}]:
            c['reviewEvidence']=self.evidence
            self.assertEqual(listening_disposition(c)[0],'program')
            with self.assertRaises(ValueError):require_listener_batch([c])
        a=[[1,2,p,'guitar'] for p in (48,52,55)]
        self.assertEqual(listening_disposition({'topic':'和弦性质','variants':{'A':a,'B':a+[[1,2,59,'guitar']]}})[0],'program')
        m=[[1,2,67,'melody']]
        self.assertEqual(listening_disposition({'topic':'旋律细节','variants':{'A':m,'B':[[1,2,66,'melody']]}})[0],'program')

    def test_other_decisions_keep_their_own_meaning(self):
        self.assertEqual(listening_disposition({'topic':'唱字归属','alternates':['这','样']})[0],'internal')
        self.assertEqual(listening_disposition({'topic':'和弦性质','alternates':['Dm','G7']})[0],'internal')
        self.assertEqual(listening_disposition({'topic':'旋律细节','alternates':[62,64]})[0],'internal')

    def test_local_key_and_clear_chromatic_note(self):
        base={'tonic_pc':0,'mode':'major'};after={'tonic_pc':2,'mode':'major'}
        sections=[{'first_character_index':8,'start_seconds':4,'source_key':after}]
        self.assertEqual(source_key_at({'lyric_index':8,'start_seconds':4},base,sections),after)
        note={'pitch_midi':63,'start_seconds':4.,'end_seconds':4.4,'confidence':.94}
        core={'pitch_midi':63,'start_seconds':4.02,'end_seconds':4.38,'support':.96,
              'independent_agreement':.94,'median_midi':63.04}
        self.assertEqual(strict_chromatic_evidence(note,[core],.5),[core])
        self.assertEqual(strict_chromatic_evidence(note,[{**core,'end_seconds':4.09}],.5),[])

if __name__=='__main__':unittest.main()
