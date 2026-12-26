"""新歌默认生成三谱十件套和离线跟谱，验收通过后追加到全部乐谱。"""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / '程序/tools'))
from platform_runtime import MODEL_PYTHON
from accompaniment_policy import CURRENT, VOICE_VERSIONS
from publish_new_song import publish_new_song, run_worker
from separation_v2 import POLICY_V1, POLICY_V2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('audio', type=Path, help='原始录音文件')
    parser.add_argument('lyrics', type=Path, help='原始歌词 TXT 文件')
    parser.add_argument('--resume-task', type=Path, help='复用已有任务中通过核验的分轨、旋律及对齐结果')
    parser.add_argument('--first-source-decision', type=Path, help='续跑时指定需要严格重放的联合节拍决定')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--stage-v3', action='store_true',
                        help='暂存七件成品和实印工程，待钢琴三件通过验收后统一发布')
    modes.add_argument('--publish-v3', action='store_true', help='完整发布新曲，也可用于续跑未发布的任务')
    parser.add_argument('--rearrange', action='store_true', help='沿用已核对的人声和节拍，重新编配')
    parser.add_argument('--separation-policy', choices=(POLICY_V2, POLICY_V1), help='新曲默认使用 RoFormer 与 Demucs 离线分轨')
    parser.add_argument('--ymt3-policy', choices=('required','auto','off'))
    parser.add_argument('--accompaniment-policy', choices=tuple(VOICE_VERSIONS), help=f'新曲默认使用 {CURRENT} 伴奏策略')
    parser.add_argument('--stage-dir', type=Path, help='隔离暂存目录，自动启用 --stage-v3')
    args = parser.parse_args(argv)
    if (args.resume_task or args.rearrange) and args.separation_policy is not None:
        parser.error('--resume-task / --rearrange 沿用已有分轨，不能指定 --separation-policy')
    if args.rearrange and not args.resume_task:
        parser.error('--rearrange 需要 --resume-task')
    for path in (args.audio, args.lyrics, MODEL_PYTHON):
        if not path.is_file():
            parser.error('找不到文件 ' + str(path))
    if args.first_source_decision and not args.resume_task:
        parser.error('指定节拍决定时需要已有任务')
    if args.stage_dir and args.publish_v3:
        parser.error('--stage-dir 只用于暂存')
    stage = args.stage_v3 or bool(args.stage_dir)
    publish = args.publish_v3 or (not stage and not args.resume_task)
    if publish and args.ymt3_policy not in (None, 'required'):
        parser.error('完整发布要求 --ymt3-policy required')
    policy = args.accompaniment_policy
    if not policy and (publish or args.rearrange or not args.resume_task):
        policy = CURRENT
    if policy and args.ymt3_policy == 'off':
        parser.error(f'伴奏策略 {policy} 需要 YourMT3+')
    options = dict(ymt3_policy=args.ymt3_policy or ('required' if policy else 'auto'))
    if policy:
        options['accompaniment_policy_version'] = policy
    if stage:
        options['destination'] = str((args.stage_dir or ROOT/'临时文件/新曲暂存').resolve())
    if args.resume_task:
        if args.rearrange:
            from pdf_delivery import check_refresh_request
            check_refresh_request(ROOT,args.resume_task)
        inputs = json.loads(args.resume_task.read_bytes())['inputs']
        if any(Path(inputs[key]).resolve() != getattr(args, key).resolve() for key in ('audio', 'lyrics')):
            parser.error('原始文件路径与任务不一致')
        options.update(task_path=str(args.resume_task.resolve()), reuse_same_task_observations=True)
        if args.first_source_decision:
            options['first_source_decision'] = str(args.first_source_decision.resolve(strict=True))
    action = 'rearrange' if args.rearrange else 'resume' if args.resume_task else 'generate'
    if action == 'generate':
        options['separation_policy'] = args.separation_policy or POLICY_V2
    request = dict(action=action, audio=str(args.audio.resolve()), lyrics=str(args.lyrics.resolve()),
                   open_editor=False, auto_export=True, format='pdf', stage_v3=stage, **options)
    if publish:
        publish_new_song(ROOT, request)
    else:
        run_worker(ROOT, request, ROOT/'临时文件/服务器任务')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
