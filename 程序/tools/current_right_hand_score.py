"""Publish the last successful right-hand arrangement for each song."""
import hashlib
import os
import re
import shutil
from score_export import sha256

def catalogue_name(source, title, workspace):
    from workspace_location import local_path
    if source:
        path = local_path(source)
        from pathlib import Path
        relative = Path(path).resolve()
        library = (workspace / '可编辑工程').resolve()
        if relative.is_relative_to(library):
            parts = relative.relative_to(library).parts
            if len(parts) > 1:
                return parts[0]
    return title


def song_version(title):
    return 'song-' + hashlib.sha256(title.encode('utf-8')).hexdigest()[:24]

def reusable_files(folder):
    names = ('project.json', 'index.html', 'guitar/preview.wav', 'guitar/score.html',
             'guitar/singing_preview.wav', 'guitar/repeat_plan.json')
    if not all((folder/name).is_file() for name in names):
        return None
    return {name:sha256(folder/name) for name in names}


def install(staging, destination):
    parent = destination.parent.resolve()
    if (staging.resolve().parent != parent or destination.resolve().parent != parent
            or not re.fullmatch(r'v[0-9]{8}_[0-9]{6}_[a-f0-9]{6}', staging.name)
            or not re.fullmatch(r'song-[a-f0-9]{24}', destination.name)):
        raise ValueError('右手另存目录无效')
    backup = parent / (destination.name + '.previous')
    if backup.exists() and not destination.exists():
        backup.rename(destination)
    if backup.exists():
        if backup.resolve().parent != parent:raise ValueError('备份路径无效')
        shutil.rmtree(backup)
    if destination.exists():
        for new in staging.rglob('*'):
            if not new.is_file():continue
            old = destination / new.relative_to(staging)
            if not old.is_file() or old.stat().st_size != new.stat().st_size or sha256(old) != sha256(new):continue
            link = new.with_name(new.name+'.reuse')
            try:
                os.link(old,link)
                link.replace(new)
            except OSError:
                link.unlink(missing_ok=True)
        destination.rename(backup)
    try:
        staging.rename(destination)
    except BaseException:
        if backup.exists():backup.rename(destination)
        raise
    return backup

def finish(backup, destination, success):
    if backup.resolve().parent != destination.resolve().parent or backup.name != destination.name+'.previous':
        raise ValueError('右手另存备份无效')
    if not success:
        shutil.rmtree(destination)
        if backup.exists():backup.rename(destination)
    elif backup.exists():
        shutil.rmtree(backup)
