"""检查默认吉他打印需要的独立依赖；不加载音乐模型。"""
import importlib.util,json,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'tools'))
from platform_runtime import CHROME,font_path

def main():
    modules={'Playwright':'playwright','Pillow':'PIL','pypdf':'pypdf','PDFium':'pypdfium2'}
    missing=[name for name,module in modules.items() if importlib.util.find_spec(module) is None]
    if 'Playwright' not in missing:
        from playwright.sync_api import sync_playwright, Error
        try:
            with sync_playwright() as pw:
                browser=pw.chromium.launch(executable_path=CHROME,headless=True)
                browser.close()
        except Error:
            missing.append('打印用的 Chromium 浏览器')
    try:
        if not font_path().is_file():missing.append('中文字体')
    except OSError:
        missing.append('中文字体')
    print(json.dumps({'printing_ready':not missing,'missing':missing},ensure_ascii=False))
    if missing:raise SystemExit('默认吉他打印缺少：'+'、'.join(missing)+'。请参照HTML/README.md准备环境。')
if __name__=='__main__':main()
