"""工作目录改名兼容：固定曲谱身份，并确认启动器连接的是当前工作区。"""
from pathlib import Path, PureWindowsPath
from functools import lru_cache
import os
import hashlib
import json
import re


def workspace_root(root):
    root = Path(root).resolve()
    return root.parent if root.name == '程序' else root


def is_run_path(path, root):
    path = Path(path).resolve()
    bases = (Path(root) / 'test_outputs/accompaniment_runs', workspace_root(root) / '可编辑工程',
             workspace_root(root) / '临时文件/命令行编配')
    return any(base.resolve() in path.parents for base in bases)


def is_score_source(path, root):
    return Path(path).resolve().is_relative_to(Path(root).resolve()) or is_run_path(path, root)


def project_identity(path, root):
    # 工作目录改名兼容：身份根只作为编号种子，不作为磁盘访问路径；目录迁移不丢失原配置。
    root = Path(root).resolve()
    actual = Path(path).resolve()
    workspace = workspace_root(root)
    edited = workspace / '可编辑工程'
    if actual.is_relative_to(edited):
        song, task_id, *rest = actual.relative_to(edited).parts
        old = Path('test_outputs/accompaniment_runs/desktop') / task_id
        relative = old.joinpath(*rest) if (workspace / old).resolve() == edited / song / task_id else actual.relative_to(workspace)
    elif actual.is_relative_to(root):
        relative = actual.relative_to(root)
    else:
        relative = actual.relative_to(workspace)
    settings = root/'data/workspace_identity.json'
    seed = root
    if settings.is_file():
        record = json.loads(settings.read_text(encoding='utf-8-sig'))
        if record.get('version') != 1 or not isinstance(record.get('identity_root'), str):
            raise ValueError('工作区身份记录无效，请保留原data/workspace_identity.json。')
        seed = PureWindowsPath(record['identity_root']) if PureWindowsPath(record['identity_root']).is_absolute() else Path(record['identity_root'])
    return hashlib.sha256(str(seed/relative).encode('utf-8')).hexdigest()[:16]


def same_workspace(health, root):
    # 工作目录改名兼容：不能仅凭应用名称复用其它工程副本的服务。
    if not isinstance(health, dict) or health.get('application') != 'guitar_right_hand_editor':
        return False
    value = health.get('workspace_root')
    return isinstance(value, str) and bool(value) and Path(value).resolve() == Path(root).resolve()


@lru_cache(maxsize=8)
def historical_roots(root):
    """读取历史根目录；当前工作目录始终由代码所在位置确定。"""
    settings = Path(root)/'data/workspace_paths.json'
    if not settings.is_file():
        return ()
    record = json.loads(settings.read_text(encoding='utf-8-sig'))
    values = record.get('historical_roots')
    if record.get('version') != 1 or not isinstance(values, list) or not all(isinstance(p, str) and PureWindowsPath(p).is_absolute() for p in values):
        raise ValueError('历史路径映射配置无效。')
    return tuple(PureWindowsPath(p) for p in values)


def local_path(value, root=None):
    """在文件读取入口返回实际路径，不修改工程中的原始字符串或摘要。"""
    if not isinstance(value, (str, os.PathLike)):
        return value
    root = Path(root) if root is not None else Path(__file__).resolve().parents[1]
    raw = os.fspath(value)
    if isinstance(raw, bytes):
        return value
    original = Path(value)
    for previous in historical_roots(root):
        try:
            relative = PureWindowsPath(raw).relative_to(previous)
        except ValueError:
            continue
        if '..' in relative.parts:
            raise ValueError('历史路径不能越出当前工程。')
        workspace = workspace_root(root)
        actual = workspace.joinpath(*relative.parts)
        if not actual.exists() and (root.joinpath(*relative.parts)).exists():
            actual = root.joinpath(*relative.parts)
        if not actual.resolve().is_relative_to(workspace.resolve()):
            raise ValueError('历史路径指向工程外部，拒绝访问。')
        original = actual
        break
    # 搬迁后证据清单仍绑定原地址及文件摘要。只读复用同一音源的特征文件。
    if (original.parent.name == 'features' and original.parent.parent.name == 'arrangement'
            and re.fullmatch(r'v1_[a-f0-9]{16}_\d+_\d+_\d+_\d+\.(?:npz|json)', original.name)
            and not original.exists()):
        workspace = workspace_root(root)
        if original.resolve().is_relative_to(workspace/'test_outputs/accompaniment_runs/desktop'):
            matches = list((workspace/'可编辑工程').glob('*/*/arrangement/features/'+original.name))
            if len(matches) == 1:
                return matches[0]
    return original
