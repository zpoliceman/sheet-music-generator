"""Assemble a portable file:// page from three separately versioned parts."""
from hashlib import sha256
from html import escape
import json
from pathlib import Path
import re
from urllib.parse import quote, urlsplit

RUNTIME = Path(__file__).resolve().parents[1]/'desktop/follow_runtime'
PARTS = ('guitar','piano','vocal')
AUDIO = ('guitar','piano','original','vocals','accompaniment')


def song_metadata(source):
    from score_export import PPQ
    from tempo_display import reference_quarter_tempo
    from score_follow_clock import audio_seconds
    c = source.clock
    points = {0,c.total_ticks}
    points.update((q-c.origin)*PPQ for q in c.mapping.quarters)
    artist,_,name = source.title.partition(' - ')
    return dict(song_id=source.song_id,title=name or source.title,artist=artist if name else '',
                key=c.project['notation']['key']['jianpu_one'],
                capo=source.project['arrangements']['guitar']['configuration'].get('capo_fret',0),
                bpm=round(reference_quarter_tempo(c.project)),
                time_map=[[t,audio_seconds(c,t)] for t in sorted(points) if 0<=t<=c.total_ticks],
                files={k:dict(path=v['path'].removeprefix('乐谱/'),sha256=v['sha256'])
                       for k,v in source.files.items()})


def relative(value):
    value = str(value).replace('\\','/')
    if not value or value.startswith('/') or urlsplit(value).scheme or any(ord(c)<32 for c in value):
        raise ValueError('只接受相对文件路径')
    return quote(value,safe='/.-_')


def compose_song_html(song_meta, parts, *, runtime_prefix='../runtime',
                      library_prefix='../../乐谱', catalogue_href='../../全部乐谱.html') -> str:
    if set(parts)!=set(PARTS):
        raise ValueError('需要吉他、钢琴和简谱各一份')
    files = song_meta['files']
    urls = {role:relative(library_prefix).rstrip('/')+'/'+relative(f['path'])
            for role,f in files.items()}
    for name in AUDIO:
        if name+'_audio' not in urls:
            raise ValueError('缺少音轨 '+name)
    clock = parts['guitar']['clock']
    for name,p in parts.items():
        if (p['schema_version']!=1 or p['part']!=name or p['song_id']!=song_meta['song_id']
                or p['pdf_sha256']!=files[name+'_pdf']['sha256'] or not p['visits'] or not p['pages']
                or any(p['clock'][k]!=clock[k] for k in ('total_frames','sample_rate','audio_origin_seconds',
                                                       'score_end_seconds','duration_seconds'))):
            raise ValueError('分谱绑定或时钟不符 '+name)
        for i,page in enumerate(p['pages'],1):
            if (page['page']!=i or not re.fullmatch('[0-9a-f]{64}',page['sha256']) or
                    page['image']!=f"p{i:03d}-{page['sha256'][:8]}.webp"):
                raise ValueError('页面摘要或路径不符')
    payload = json.dumps(dict(meta=song_meta,parts=parts,urls=urls),ensure_ascii=False,
                         allow_nan=False,separators=(',',':'))
    values = dict(title=escape(song_meta['title']),catalogue=escape(relative(catalogue_href)),
                  runtime=escape(relative(runtime_prefix).rstrip('/')),
                  data=payload.replace('<',r'\u003c').replace('>',r'\u003e').replace('&',r'\u0026'))
    template = (RUNTIME/'template.html').read_text(encoding='utf8')
    return re.sub(r'@@(\w+)@@',lambda m:values[m[1]],template)


def check_digest(path, expected):
    if sha256(Path(path).read_bytes()).hexdigest()!=expected:
        raise ValueError(f'摘要不符 {path}')


def read_parts(directory, hashes=None):
    result = {}
    for name in PARTS:
        folder = Path(directory)/name
        path = folder/f'follow_{name}.json'
        if hashes is not None:
            check_digest(path,hashes[name])
        p = json.loads(path.read_bytes())
        for page in p['pages']:
            image = folder/page['image']
            if image.resolve().parent!=folder.resolve():
                raise ValueError('谱图路径越界')
            check_digest(image,page['sha256'])
        result[name] = p
    return result


def write_song(directory, song_meta, *, hashes=None, **options):
    directory = Path(directory)
    html = compose_song_html(song_meta,read_parts(directory,hashes),**options)
    runtime = directory/options.get('runtime_prefix','../runtime')
    runtime.mkdir(parents=True,exist_ok=True)
    for name in ('player.css','player.js'):
        data = (RUNTIME/name).read_bytes()
        (runtime/name).write_bytes(data)
        check_digest(runtime/name,sha256(data).hexdigest())
    path = directory/'试听.html'
    page = html.encode('utf8')
    tmp = path.with_suffix('.html.tmp')
    tmp.write_bytes(page)
    digest = sha256(page).hexdigest()
    check_digest(tmp,digest)
    tmp.replace(path)
    return digest

def _entry_data(path):
    text = Path(path).read_text(encoding='utf8')
    tag = '<script type="application/json" id="score-data">'
    if text.count(tag)!=1:
        raise ValueError('试听页缺少唯一曲目数据')
    return json.loads(text.split(tag,1)[1].split('</script>',1)[0])


def entry_metadata(path):
    return _entry_data(path)['meta']


def recompose(entry, parts, local_hashes):
    """Use the incoming song metadata, keeping only the locally printed guitar."""
    meta = entry_metadata(entry)
    for role in ('guitar_audio','guitar_pdf','guitar_midi'):
        meta['files'][role]['sha256'] = local_hashes[role]
    return compose_song_html(meta,parts).encode('utf8')


def recompose_audio_revision(entry, parts, audio_hashes):
    from guitar_audio_revisions import AUDIO_ROLES_V2
    if set(audio_hashes) != set(AUDIO_ROLES_V2):
        raise ValueError('必须且只能更新四条服务器音轨')
    original = _entry_data(entry)
    if original['parts'] != parts:
        raise ValueError('服务器音频修订不能改变跟谱数据')
    meta = original['meta']
    if len(meta['files']) != 10:
        raise ValueError('跟谱入口十件套不完整')
    for role, digest in audio_hashes.items():
        if not re.fullmatch('[0-9a-f]{64}', digest):
            raise ValueError('无效音频摘要 ' + role)
        meta['files'][role]['sha256'] = digest
    return compose_song_html(meta, parts).encode('utf8')


if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument('--recompose',type=Path,required=True)
    args=parser.parse_args()
    request=json.loads(args.recompose.read_bytes())
    parts={name:json.loads(Path(request['parts'][name]).read_bytes()) for name in PARTS}
    html=recompose(request['entry'],parts,request['local_sha256'])
    Path(request['output']).write_bytes(html)
