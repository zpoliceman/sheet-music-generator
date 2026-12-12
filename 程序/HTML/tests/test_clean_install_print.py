"""Measure adjacent synthetic lyric cells in the actual Windows print browser."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from HTML.printing import performance


class WindowsPrintSpacing(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows Chrome and Microsoft YaHei')
    def test_adjacent_lyrics_fit_without_changing_font_size(self):
        from platform_runtime import CHROME, PRINT_PYTHON
        python = PRINT_PYTHON
        if not python.is_file():
            self.skipTest('Install the local print environment to run the browser check.')
        staff = ('<svg width="200" height="60" viewBox="0 0 400 120">'
                 '<g font-size="26.00372279" text-anchor="middle">'
                 '<text x="50" y="60" data-lyric="1">字</text>'
                 '<text x="78.8" y="60" data-lyric="2">符</text></g></svg>')
        with patch.object(performance, 'four_bar_form', return_value={'measures': []}), patch.object(
                performance, 'content', return_value=([staff], [], [], [])):
            project = {'accepted_vocal_project': {'title': 'sample'},
                       'arrangements': {'guitar': {}}, 'shared_analysis': {}}
            html = performance.html_document(project, {}, [], 210, '100', native=[])[0]
        probe = """
from pathlib import Path
import sys
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    browser = p.chromium.launch(executable_path=sys.argv[2], headless=True)
    page = browser.new_page()
    page.goto(Path(sys.argv[1]).as_uri())
    page.emulate_media(media='print')
    page.evaluate('document.fonts.ready')
    width, gap, mode = page.evaluate('''() => {
        const [a,b] = document.querySelectorAll('[data-lyric]');
        return [parseFloat(getComputedStyle(a).fontSize),
                b.getBoundingClientRect().left-a.getBoundingClientRect().right,
                getComputedStyle(a).textRendering];
    }''')
    browser.close()
assert 26 < width < 26.01 and gap >= -0.3, (width,gap,mode)
"""
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / 'synthetic.html'
            source.write_text(html, encoding='utf-8')
            subprocess.run([str(python), '-B', '-c', probe, str(source), CHROME], check=True)


if __name__ == '__main__':
    unittest.main()
