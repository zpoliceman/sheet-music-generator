from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from printed_guitar_baseline import editor_path, file_hash, shared_choices
from guitar_pattern_selection import _shape
from publish_local_right_hand import catalogue_entry


class PublishedGuitarTests(unittest.TestCase):
    def test_latest_pdf_must_match_editor(self):
        with TemporaryDirectory() as tmp:
            workspace=Path(tmp)
            program=workspace/'程序'
            folder=program/'HTML/runtime/default_right_hand_sources/example'
            (folder/'editor').mkdir(parents=True)
            current=workspace/'主机回传/乐谱/测试/吉他伴奏谱.pdf'
            current.parent.mkdir(parents=True)
            current.write_bytes(b'published')
            raw=workspace/'raw.json'
            raw.write_bytes(b'raw')
            target=folder/'editor/project.json'
            target.write_bytes(b'editor')
            binding=dict(song='测试',original_sha256=file_hash(raw),editor_sha256=file_hash(target),
                         default_pdf_sha256=file_hash(current))
            (folder/'编辑来源.json').write_text(json.dumps(binding),encoding='utf8')
            self.assertEqual(editor_path(program,'example',raw),target)
            current.write_bytes(b'new default')
            with self.assertRaises(ValueError):
                editor_path(program,'example',raw)

    def test_song_named_pdf_preferred_for_editor_binding(self):
        with TemporaryDirectory() as tmp:
            workspace=Path(tmp)
            program=workspace/'程序'
            folder=program/'HTML/runtime/default_right_hand_sources/named'
            (folder/'editor').mkdir(parents=True)
            returned=workspace/'成品乐谱/服务器回传'
            named=returned/'乐谱/歌手 - 歌名/歌手 - 歌名_吉他弹唱谱.pdf'
            named.parent.mkdir(parents=True)
            named.write_bytes(b'named-pdf')
            older=named.with_name('歌手 - 歌名_吉他伴奏谱.pdf')
            older.write_bytes(b'old-pdf')
            entries=[{'path':path.relative_to(returned).as_posix()} for path in (older,named)]
            self.assertEqual(catalogue_entry({'files':entries},'歌手 - 歌名'),entries[1])
            raw=workspace/'raw.json'
            raw.write_bytes(b'raw')
            target=folder/'editor/project.json'
            target.write_bytes(b'editor')
            binding=dict(song='歌手 - 歌名',original_sha256=file_hash(raw),editor_sha256=file_hash(target),
                         default_pdf_sha256=file_hash(named))
            (folder/'编辑来源.json').write_text(json.dumps(binding),encoding='utf8')
            self.assertEqual(editor_path(program,'named',raw),target)

    def test_selecting_second_visit_changes_printed_first_visit(self):
        bars=[{'start_tick':t,'end_tick':t+1920} for t in (0,1920,4320)]
        choice={'pattern_id':'A01','cycle_ticks':1920}
        rows, selected=shared_choices({'printed':[1,2,2]},bars,
                                      [({'measures':[3],'start_tick':0},choice)],{2,3})
        self.assertEqual(selected,{2,3})
        self.assertEqual([block['start_tick'] for block,_ in rows],[1920,4320])
        self.assertEqual(shared_choices({'printed':[1,2,2]},bars,
                                        [({'measures':[3],'start_tick':0},choice)],{3})[1],set())

    def test_short_chord_checks_only_strings_plucked_during_it(self):
        from unittest.mock import patch
        # xx0232: 四弦空弦是 D，五弦不发声。
        chord={'default_shape':'D','default_frets':{'4':0,'3':2,'2':3,'1':2},'bass_pc':2,'name':'D'}
        with patch('approved_guitar_grips.require_printed'):
            shape,bass=_shape(chord,0,['B'],{},0)
            self.assertEqual(bass,4)
            self.assertEqual(shape['frets'],chord['default_frets'])
            with self.assertRaises(ValueError):
                _shape(chord,0,['5'],{},0)

    def test_conflicts_use_printed_bar_numbers_with_pickup_and_repeat(self):
        from unittest.mock import patch
        from guitar_pattern_selection import compile_selection, ChordSelectionError
        rows = [dict(number=i+1, pickup=i==0, start_tick=t, end_tick=z)
                for i,(t,z) in enumerate([(0,480),(480,2400),(2400,4320),(4320,6240)])]
        project = {'accepted_vocal_project':{'timing':{'meter':[4,4]}},
                   'arrangements':{'guitar':{'notes':[]}},
                   'printed_default_source':{'printed':[1,2,3,2]}}
        chord = dict(default_shape='D', default_frets={'4':0,'3':2,'2':3,'1':2},
                     bass_pc=2, name='D', id='d', start_tick=480, end_tick=6240)
        plan = {'ranges':[{'start_measure':2,'end_measure':3,'choice':{'pattern_id':'A23'}}]}
        with patch('guitar_pattern_selection._scope_view',return_value=(rows,[],{2,3,4},[])), \
             patch('guitar_pattern_selection.guitar_shared_view',return_value={'harmony':[chord]}), \
             self.assertRaises(ChordSelectionError) as caught:
            compile_selection(project,plan)
        first,second = caught.exception.messages
        self.assertIn('第1小节第2拍后半拍（D）〔与所选第3小节共用〕',first)
        self.assertIn('低音弦只有四弦能响',first)
        self.assertIn('第2小节第2拍后半拍（D）',second)


if __name__=='__main__':
    unittest.main()
