"""生成结束后，按磁盘上最终文件写清单；不替代曲谱和音频检查。"""
import hashlib
import json
import os
from pathlib import Path
import tempfile


def base_exporter(manifest):
    exporter = manifest.get('exporter')
    if exporter != 'guitar_performing_score':
        return exporter
    # 旧版装入弹唱反复谱时覆盖了原标记，两条导出路线留下的实际校验文件不同。
    reports = {entry['path'] for entry in manifest['files']} & {'export_validation.json', 'validation.json'}
    if len(reports) != 1:
        raise ValueError('旧版弹唱谱的文件清单无法确定唯一的成品检查报告。')
    return 'variable_measure_timeline' if 'export_validation.json' in reports else None


def write_manifest(output, *, exporter=None):
    output = Path(output).resolve(strict=True)
    target = output / 'manifest.json'
    files = []
    for path in sorted(output.rglob('*')):
        if path == target or not path.is_file():
            continue
        if not path.resolve().is_relative_to(output):
            raise ValueError('生成文件指向输出目录之外，不能写清单：' + str(path))
        before = path.stat()
        digest = hashlib.sha256()
        size = 0
        with path.open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
                size += len(block)
        after = path.stat()
        if size != before.st_size or (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
            raise ValueError('生成文件在写清单期间改变，不能报告完整：' + str(path))
        files.append({'path': path.relative_to(output).as_posix(),
                      'sha256': digest.hexdigest(), 'bytes': size})
    if not files:
        raise ValueError('输出目录没有实际文件，不能写空清单。')
    document = ({'version': 1, 'exporter': exporter} if exporter else {'schema_version': 1})
    document['files'] = files
    descriptor, temporary = tempfile.mkstemp(prefix='.manifest-', suffix='.tmp', dir=output)
    temporary = Path(temporary)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8', newline='\n') as stream:
            json.dump(document, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()
    return document
