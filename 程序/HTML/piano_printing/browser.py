"""Measure and print vector systems with the server's existing Playwright environment."""
import json
from pathlib import Path
import sys

from playwright.sync_api import sync_playwright

HTML = """<!doctype html><meta charset="utf-8">
<style>
@page{size:A4 portrait;margin:0}
*{box-sizing:border-box}
body{margin:0;color:#18222b;font-family:'Noto Sans CJK SC',sans-serif}
.page{position:relative;width:210mm;height:297mm;break-after:page}
.page:last-child{break-after:auto}
header,footer{position:absolute;left:13mm;width:184mm;display:flex;align-items:center;
justify-content:space-between}
header{top:12.3mm;height:10mm;border-bottom:.24mm solid #273d4b;padding-bottom:1.6mm}
header b{font-size:15pt;font-weight:700;letter-spacing:.18mm}
header small{font-size:9.5pt;margin-left:3mm}
header span{font-size:9pt;letter-spacing:.55mm}
footer{bottom:12.1mm;height:5.8mm;border-top:.15mm solid #9aa5aa;padding-top:1mm;
font-size:8.2pt;color:#41545f}
.row{position:absolute;left:13mm;width:184mm;height:82mm;overflow:visible}
.ink{fill:#12191d;color:#12191d;stroke:#12191d}
.ink path{stroke:currentColor}
.ink use{stroke:none}
text{fill:#12191d}
</style><body></body>"""


def print_book(folder, *, executable_path=None):
    payload = json.loads((folder/'layout.json').read_bytes())
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=executable_path)
        page = browser.new_page(viewport={'width': 900, 'height': 1200})
        page.emulate_media(media='print')
        page.set_content(HTML)
        page.add_script_tag(path=str(Path(__file__).with_name('layout.js')))
        stats = page.evaluate('data => window.engrave(data)', payload)
        stats['chrome'] = browser.version
        (folder/'geometry.json').write_text(json.dumps(stats, indent=2, ensure_ascii=False))
        (folder/'follow_piano.json').write_text(
            json.dumps(page.evaluate('window.followPiano'), allow_nan=False), encoding='utf8')
        page.pdf(path=str(folder/'钢琴弹唱谱.pdf'), print_background=True, prefer_css_page_size=True)
        browser.close()
    print(folder, stats['count'], stats['warnings'][:5], len(stats['warnings']), flush=True)


if __name__ == '__main__':
    print_book(Path(sys.argv[1]))
