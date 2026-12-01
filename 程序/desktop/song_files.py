"""把每次制谱的歌词时间和试听放在歌名下面，保留工程原件。"""
from itertools import groupby
import json
import os
from pathlib import Path
import re


def song_name(audio, workspace):
    path = Path(audio)
    name = path.parent.name if path.parent.parent in (workspace / '原始音源', workspace / 'test_music') else path.stem
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).strip(' .')[:100] or '歌曲'


def publish_song_files(workspace, task, project):
    project = Path(project).resolve()
    song = song_name(task['inputs']['audio'], workspace)
    version = task['id']
    if project.parent.parent.parent.name == 'attempts':
        version += '_' + project.parent.parent.name
    text_dir = workspace / '程序生成的文本' / song / version
    text_dir.mkdir(parents=True, exist_ok=True)
    timing = text_dir / '歌词演唱时间.txt'
    if not timing.exists():
        data = json.loads(project.read_text(encoding='utf-8-sig'))['accepted_vocal_project']
        chars = data['lyrics']['characters']
        lines = [song, '每行开头是程序估计这一句开始演唱的时间，按原录音计时。', '']
        for _, group in groupby(chars, key=lambda ch: ch.get('line_index')):
            row = [ch for ch in group if ch.get('human_review', {}).get('status') != 'user_confirmed_elided']
            if not row:
                continue
            start = next((ch['start_seconds'] for ch in row if ch.get('start_seconds') is not None), None)
            clock = '时间待核对' if start is None else f'{int(start // 60):02}:{start % 60:05.2f}'
            words = []
            for index, ch in enumerate(row):
                if ch.get('human_review',{}).get('status')=='sustained_with_previous':
                    words.append('（延音）')
                    continue
                if index and row[index - 1].get('unit_kind') == ch.get('unit_kind') == 'english_word':
                    words.append(' ')
                words.append(ch['text'])
            lines.append(clock + '　' + ''.join(words))
        with timing.open('x', encoding='utf-8-sig') as stream:
            stream.write('\n'.join(lines) + '\n')
    listen_dir = workspace / '试听' / song / version
    guitar_audio=project.parent/'guitar'
    if (guitar_audio/'弹唱反复/preview.wav').is_file():
        from guitar_song_form import source_digest
        score=json.loads(project.read_bytes())
        if score.get('guitar_performance_edition',{}).get('source')==source_digest(score):
            guitar_audio=guitar_audio/'弹唱反复'
    coverage=guitar_audio/'和弦实际发声待校对.txt'
    sources = [(coverage if coverage.is_file() else project.parent / '和弦实际发声待校对.txt', text_dir / '和弦实际发声待校对.txt'),
               (guitar_audio / 'preview.wav', listen_dir / '吉他伴奏.wav'),
               (guitar_audio / 'singing_preview.wav', listen_dir / '人声和吉他.wav'),
               (project.parent / 'vocal/preview.wav', listen_dir / '简谱旋律.wav')]
    for source, target in sources:
        if source.is_file() and not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            os.link(source, target)
    return text_dir
