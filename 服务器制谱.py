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
    parser.add_argument('--resume-task', type=Path, help='复用已有任务中通过核验的分轨、旋律及对齐结果')
    parser.add_argument('--first-source-decision', type=Path, help='续跑时指定需要严格重放的联合节拍决定')
    parser.add_argument('--stage-v3', action='store_true',
                        help='暂存七件成品和实印工程，待钢琴三件通过验收后统一发布')
    parser.add_argument('--rearrange', action='store_true', help='沿用已核对的人声和节拍，重新编配')
    parser.add_argument('--ymt3-policy', choices=('required','auto','off'), default='auto')
    parser.add_argument('--stage-dir', type=Path, help='隔离暂存目录，自动启用 --stage-v3')
    args = parser.parse_args()
    if args.rearrange and not args.resume_task:
        parser.error('--rearrange 需要 --resume-task')
    for path in (args.audio, args.lyrics, MODEL_PYTHON):
        if not path.is_file():
            parser.error('找不到文件 ' + str(path))
    if args.first_source_decision and not args.resume_task:
        parser.error('指定节拍决定时需要已有任务')
    options = dict(ymt3_policy=args.ymt3_policy)
    if args.stage_dir:
        options['destination'] = str(args.stage_dir.resolve())
        args.stage_v3 = True
    if args.resume_task:
        inputs = json.loads(args.resume_task.read_bytes())['inputs']
        if any(Path(inputs[key]).resolve() != getattr(args, key).resolve() for key in ('audio', 'lyrics')):
            parser.error('原始文件路径与任务不一致')
        options.update(task_path=str(args.resume_task.resolve()), reuse_same_task_observations=True)
        if args.first_source_decision:
            options['first_source_decision'] = str(args.first_source_decision.resolve(strict=True))
    folder = ROOT / '临时文件/服务器任务'
    folder.mkdir(parents=True, exist_ok=True)
    request = folder / (uuid.uuid4().hex + '.json')
    request.write_text(json.dumps(dict(action='rearrange' if args.rearrange else 'resume' if args.resume_task else 'generate', audio=str(args.audio.resolve()),
        lyrics=str(args.lyrics.resolve()), open_editor=False, auto_export=True, format='pdf',
        stage_v3=args.stage_v3, **options),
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
