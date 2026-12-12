"""Exercise the print checks on a synthetic two-pass system in real Chrome."""
import os
from pathlib import Path
import subprocess
import sys
import unittest

HTML = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HTML.parent / 'tools'))
from platform_runtime import CHROME, PRINT_PYTHON


def check_system():
    sys.path.insert(0, str(HTML))
    from playwright.sync_api import sync_playwright
    from printing.engine import navigation_and_variant_check
    from printing.vertical_geometry import MEASURE

    system = """
    <div class="music-row"><svg viewBox="0 0 200 420" width="200" height="420">
      <g data-print-measure="1">
        <g data-inline-chart="true" data-chord-name="Dm7"><rect x="12" y="56" width="55" height="25"/></g>
        <g data-shared-tab="true"><line class="tab-string-line" x1="0" x2="190" y1="110" y2="110" stroke="black"/></g>
        <svg data-vocal-pass="1" y="115" width="180" height="60" viewBox="0 88 180 60"><text x="10" y="118">1</text></svg>
        <svg data-vocal-pass="2" y="180" width="180" height="60" viewBox="0 88 180 60"><text x="10" y="118">2</text></svg>
        <g data-variant-source-measure="5" data-variant-canonical-measure="1">
          <g data-shared-tab="true"><line class="tab-string-line" x1="0" x2="190" y1="300" y2="300" stroke="black"/></g>
        </g>
        <g data-print-marker="segno"><text x="30" y="34">共用段</text></g>
      </g>
      <g data-volta-kind="volta_1"><line x1="5" x2="190" y1="14" y2="14" stroke="black"/><text x="10" y="34">1.</text></g>
    </svg></div>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROME, headless=True)
        page = browser.new_page()
        page.set_content(system)
        row = page.locator('.music-row > svg')
        options = dict(first=26, step=60, clear=3)
        with_variant = row.evaluate(MEASURE, options)
        variant = page.locator('[data-variant-source-measure]')
        variant.evaluate("g=>g.setAttribute('transform','translate(0,90)')")
        assert row.evaluate(MEASURE, options) == with_variant

        check = navigation_and_variant_check(page)
        assert check['issues'] == [] and len(check['variantRows']) == 1 and check['markerChartPairs'] == 3, check
        for selector in ('[data-print-marker]', '[data-volta-kind]'):
            marker = page.locator(selector)
            marker.evaluate("g=>g.setAttribute('transform','translate(0,45)')")
            assert any(i['kind'] == 'navigation_chart_overlap' for i in navigation_and_variant_check(page)['issues'])
            marker.evaluate("g=>g.removeAttribute('transform')")
        page.locator('[data-vocal-pass="1"]').evaluate("e=>e.setAttribute('y','270')")
        assert any(i['kind'] == 'variant_main_tab_vocal_gap' for i in navigation_and_variant_check(page)['issues'])
        variant.evaluate("g=>g.setAttribute('transform','translate(0,150)')")
        assert any(i['kind'] == 'variant_vertical_bounds' for i in navigation_and_variant_check(page)['issues'])
        browser.close()


class VariantNavigationLayout(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt' and PRINT_PYTHON.is_file(), 'Windows print environment')
    def test_variant_clearances_and_navigation_chart_collisions(self):
        subprocess.run([PRINT_PYTHON, '-B', __file__], check=True)


if __name__ == '__main__':
    check_system()
