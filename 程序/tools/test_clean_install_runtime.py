"""First-run checks using synthetic notation and a small in-memory download."""
from importlib.util import find_spec
import hashlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import source_timing_evidence as timing


class FirstRunModels(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows desktop font path')
    def test_native_font_loading_from_desktop_working_directory(self):
        program = Path(sys.prefix).parent
        code = """
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from notation_renderer import verovio
toolkit = verovio.toolkit()
mei = '''<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.0">
<music><body><mdiv><score><scoreDef><staffGrp><staffDef n="1" lines="5"/>
</staffGrp></scoreDef><section><measure n="1"><staff n="1"><layer n="1">
<note pname="c" oct="4" dur="4"/></layer></staff></measure></section>
</score></mdiv></body></music></mei>'''
assert toolkit.loadData(mei) and toolkit.getPageCount() == 1
assert '<svg' in toolkit.renderToSVG(1)
"""
        subprocess.run([sys.executable, '-B', '-c', code, str(Path(find_spec('notation_renderer').origin).parent)],
                       cwd=program, check=True)

    def test_download_validate_reuse_and_reject_invalid_contents(self):
        good = b'synthetic model bytes'
        with tempfile.TemporaryDirectory() as d, patch.object(
                timing, 'CHECKPOINT_SHA256', hashlib.sha256(good).hexdigest()):
            path = Path(d) / 'cache' / 'final.ckpt'
            with patch.object(timing, 'urlopen', return_value=io.BytesIO(b'incomplete')):
                with self.assertRaises(ValueError):
                    timing.ensure_beat_checkpoint(path)
            self.assertEqual(list(path.parent.iterdir()), [])
            with patch.object(timing, 'urlopen', return_value=io.BytesIO(good)) as download:
                timing.ensure_beat_checkpoint(path)
                timing.ensure_beat_checkpoint(path)
                download.assert_called_once()
            self.assertEqual(path.read_bytes(), good)
            path.write_bytes(b'bad local file')
            with patch.object(timing, 'urlopen') as download, self.assertRaises(ValueError):
                timing.ensure_beat_checkpoint(path)
            download.assert_not_called()
            self.assertEqual(path.read_bytes(), b'bad local file')


if __name__ == '__main__':
    unittest.main()
