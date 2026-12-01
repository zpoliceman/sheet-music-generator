"""在服务器上从录音和歌词生成吉他谱和人声简谱。"""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / '程序/tools'))
from platform_runtime import MODEL_PYTHON


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('audio', type=Path, help='原始录音文件')
    parser.add_argument('lyrics', type=Path, help='原始歌词 TXT 文件')
    args = parser.parse_args()
    for path in (args.audio, args.lyrics, MODEL_PYTHON):
        if not path.is_file():
            parser.error('找不到文件 ' + str(path))
    folder = ROOT / '临时文件/服务器任务'
    folder.mkdir(parents=True, exist_ok=True)
    request = folder / (uuid.uuid4().hex + '.json')
    request.write_text(json.dumps(dict(action='generate', audio=str(args.audio.resolve()),
        lyrics=str(args.lyrics.resolve()), open_editor=False, auto_export=True, format='pdf'),
        ensure_ascii=False), encoding='utf-8')
    print('任务进度和最后结果保存在', request.with_suffix('.status.json'), flush=True)
    process = subprocess.run([MODEL_PYTHON, '-B', ROOT / '程序/desktop/worker.py', '--request', request])
    status = request.with_suffix('.status.json')
    if status.is_file():
        result = json.loads(status.read_bytes())
        print(result.get('summary') or result.get('message'))
        for key in ('task_path', 'text_folder', 'export_folder', 'version_warning'):
            if result['result'].get(key):
                print(result['result'][key])
    return process.returncode


if __name__ == '__main__':
    raise SystemExit(main())
