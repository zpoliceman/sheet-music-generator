import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'desktop'))
import score_versions as versions


class RetentionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.bin = self.root/'模拟回收站'
        self.bin.mkdir()
        (self.root/'全部乐谱.html').write_text('<table><tbody></tbody></table>',encoding='utf8')

    def save(self, n, song='歌手 - 歌曲', reference=None, bad=False):
        job = self.root/'可编辑工程'/song/str(n)
        score = job/'score/project.json'
        score.parent.mkdir(exist_ok=True,parents=True)
        score.write_text(json.dumps({'source':str(reference or '')}),encoding='utf8')
        output=self.root/'成品乐谱'/song/str(n)
        output.mkdir(parents=True,exist_ok=True)
        pdfs=[(output/name,1) for name in ('吉他谱.pdf','简谱.pdf')]
        for f,_ in pdfs:f.write_bytes(b'bad' if bad else b'%PDF-1.7')
        def move(folder):
            folder.rename(self.bin/(folder.parent.parent.name+folder.name))
        versions.register(self.root,song,score,output=output,pdfs=pdfs,retire=move)
        return job,output

    def test_only_fourth_recycles_and_repeated_export_does_not_age(self):
        first,output=self.save(1)
        self.save(2);self.save(3);self.save(3)
        self.assertTrue(first.is_dir())
        self.save(4)
        self.assertFalse(output.exists());self.assertFalse(first.exists())
        state=versions.load(versions.state_file(self.root,'歌手 - 歌曲'))
        self.assertEqual([Path(r['project']).parents[1].name for r in state['versions']],['4','3','2'])
        self.assertIn('/4/',(self.root/'全部乐谱.html').read_text('utf8'))
        self.assertFalse(state['pending'])

    def test_modified_saved_and_referenced_work_survive(self):
        a,output=self.save(1)
        (output/'自己改的谱.pdf').write_bytes(b'personal')
        self.save(2);self.save(3);self.save(4,reference=a/'score/project.json')
        self.assertTrue(a.is_dir());self.assertTrue((output/'自己改的谱.pdf').exists())
        b=self.root/'可编辑工程/歌手 - 歌曲/2/editor/saved/自己的弹法'
        b.mkdir(parents=True);(b/'project.json').write_text('{}')
        self.save(5)
        self.assertTrue((b/'project.json').exists())

    def test_other_song_and_failed_print_do_not_expire(self):
        a,out=self.save(1)
        self.save(2);self.save(3);self.save(1,song='另一首歌')
        with self.assertRaises(ValueError):
            self.save(4,bad=True)
        self.assertTrue(a.is_dir());self.assertTrue(out.is_dir())
        self.assertEqual(len(versions.load(versions.state_file(self.root,'歌手 - 歌曲'))['versions']),3)

    def test_desktop_publishes_before_recycling(self):
        import worker
        root=self.root
        program=root/'程序'
        song='歌手 - 歌曲'
        def move(folder):
            folder.rename(self.bin/(folder.parent.parent.name+folder.name))
        def register(*args):
            return versions.register(*args,retire=move)
        class PrintOperation:
            request={'format':'both'}
            def __init__(self):
                self.result={}
            def update(self,*args):pass
            def check_cancel(self):pass
            def command(self,args,log):
                out=Path(args[-1]);out.mkdir()
                files=[]
                for name in ('吉他谱.pdf','简谱.pdf'):
                    p=out/name;p.write_bytes(b'%PDF-1.7')
                    files.append(dict(kind='pdf',path=name,sha256=versions.digest(p)))
                worker.write(out/'desktop_export.json',dict(passed=True,files=files,guitar={'pages':1},vocal={'pages':1}))
        with patch.multiple(worker,ROOT=program,WORKSPACE=root,TASKS=root/'可编辑工程',
                            register_score_version=register,recycle=move):
            for n in range(4):
                job=root/'可编辑工程'/song/str(n)
                project=job/'score/project.json'
                project.parent.mkdir(parents=True);project.write_text(json.dumps({'accepted_vocal_project':{'timing':{}},'shared_analysis':{}}))
                task=job/'task.json'
                worker.write(task,dict(id=str(n),title=song,status='generated',folder=str(job),
                    project_path=str(project),inputs={'audio':str(root/'原始音源'/song/'demo.wav')}))
                op=PrintOperation()
                worker.export(op,task)
                self.assertNotIn('version_warning',op.result)
                self.assertTrue(Path(op.result['export_folder']).is_dir())
        self.assertEqual(len(list((root/'成品乐谱'/song).iterdir())),3)
        self.assertFalse((root/'可编辑工程'/song/'0').exists())
