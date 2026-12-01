"""Printed measure boundaries used by the guitar and vocal scores."""
from xml.etree import ElementTree as ET

SVG_LINE = '{http://www.w3.org/2000/svg}line'
BARLINE_WIDTH = 3.2


def draw_barline(parent, x, top, bottom, staff):
    x = f'{x:g}'
    return ET.SubElement(parent, SVG_LINE, {
        'x1': x, 'x2': x, 'y1': str(top), 'y2': str(bottom),
        'stroke': '#111', 'stroke-width': str(BARLINE_WIDTH), 'data-barline': staff,
    })


def replace_vocal_barlines(layer, positions):
    # The editable notation stores both edges in each measure. Strip only
    # these rules, leaving underlines, stems, and slurs in the source intact.
    for parent in layer.iter():
        for line in list(parent):
            if (line.tag == SVG_LINE and line.get('x1') == line.get('x2')
                    and line.get('y1') == '88' and line.get('y2') == '180'):
                parent.remove(line)
    for x in positions:
        draw_barline(layer, x, 88, 143, 'vocal')
