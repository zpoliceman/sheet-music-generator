"""新尝试只复用同一任务已校验的音频观察；重新构建音乐决定和来源账本。"""
from pathlib import Path
import hashlib,json,shutil

def seed(source,target):
    source=Path(source).resolve(strict=True);target=Path(target).resolve();target.mkdir(parents=True,exist_ok=True)
    files=list(source.glob('v*_*.npz'))+list((source/'instrumental_source').glob('polyphonic_*.npz'))
    records=[]
    for data in files:
        data=data.resolve(strict=True);meta=data.with_suffix('.json')
        if not data.is_relative_to(source) or not meta.is_file() or data.is_symlink():raise ValueError('音频观察缓存越出原任务目录或缺少绑定')
        binding=json.loads(meta.read_text(encoding='utf-8-sig'))
        if not (binding.get('source_sha256') or binding.get('binding',{}).get('source_sha256')):raise ValueError('音频观察缓存缺少原音摘要')
        for original in (data,meta):
            destination=target/original.relative_to(source);destination.parent.mkdir(parents=True,exist_ok=True)
            digest=hashlib.file_digest(original.open('rb'),'sha256').hexdigest()
            if destination.exists():
                if hashlib.file_digest(destination.open('rb'),'sha256').hexdigest()!=digest:raise ValueError('新尝试中已有不同音频缓存')
            else:shutil.copyfile(original,destination)
            records.append({'parent':str(original),'copy':str(destination),'sha256':digest})
    return {'scope':'same_task_audio_and_polyphonic_observations_only','music_decisions_reused':False,'files':records}
