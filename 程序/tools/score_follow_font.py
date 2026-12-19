"""Optional Windows-only subprocess profile for Linux print font metrics."""
import runpy
import sys
from functools import lru_cache
from pathlib import Path


def main():
    from PIL import ImageFont, features
    import platform_runtime
    directory = Path(sys.argv[1])
    regular, bold = [directory/f'NotoSansCJK-{s}.ttc' for s in ('Regular','Bold')]
    platform_runtime.font_path = lambda heavy=False: bold if heavy else regular
    if not features.check('raqm'):
        # Basic FreeType rounds advance widths to pixels. Measure at 64x
        # in this child only to retain the Linux 26.6 fixed-point precision.
        original = ImageFont.FreeTypeFont.getlength

        @lru_cache(128)
        def large(path,size):
            return ImageFont.truetype(path,size*64)

        def length(face,text,*args,**kwargs):
            if Path(face.path) in (regular,bold):
                return original(large(face.path,face.size),text,*args,**kwargs)/64
            return original(face,text,*args,**kwargs)
        ImageFont.FreeTypeFont.getlength = length
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'HTML'))
    sys.argv = sys.argv[2:]
    if sys.argv[0]=='printing.engine':
        runpy.run_module(sys.argv[0],run_name='__main__')
    else:
        runpy.run_path(sys.argv[0],run_name='__main__')


if __name__ == '__main__':
    main()
