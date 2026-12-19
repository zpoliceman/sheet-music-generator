"""Run in a private build directory. Require verified inputs and audit every export before publishing."""
from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess

from piano_v2_stage import unpack


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')


def physical(s, a):
    from audit_piano_v2 import _metrics, gate_errors
    from piano_v2_validate import validate_playability
    from piano_v2_pedal import simulate_sounding_spans, check_bass_mud
    result = validate_playability(a.notes, s.clock, pedal=a.pedal, profile='standard_easy',
                                  gate=s.gate, chords=s.chords, actual_measure_timeline=s.actual_measure_timeline)
    gates = gate_errors(s, result['sounding_spans'])
    mud = check_bass_mud(simulate_sounding_spans(a.notes, a.pedal, s.clock), s.chords)
    details = _metrics(a.notes, s.clock)
    if (a.profile != 'standard_easy' or not result['valid'] or gates or mud
            or details['max_semitones'] > 10 or details['max_mm'] > 145
            or details['hands']['left']['keys'] > 3 or details['hands']['right']['keys'] > 4
            or any(n.get('finger') not in range(1,6) for n in a.notes)):
        raise ValueError((s.song, result['errors'][:3], gates, mud, details))
    return dict(profile=a.profile, errors=0, gate_errors=0, mud=0, **details)


def build(path, *, release=None):
    from piano_printing import engrave, proof
    from piano_v2_audio import write_midi, render
    s,a = unpack(path)
    checks = physical(s,a)
    out = Path('out') / path.name.split('.')[0]
    out.mkdir(parents=True, exist_ok=True)
    midi = write_midi(out/'钢琴弹唱谱.mid', s, a)
    music = engrave.prepare(path)
    if music != out:
        raise ValueError(music)
    subprocess.run(['/usr/bin/python3','-c', """
from lxml import etree as e
from pathlib import Path
import sys
schema=e.XMLSchema(e.fromstring(Path('xsd/musicxml.xsd').read_bytes().replace(
    b'http://www.musicxml.org/xsd/',b'xsd/')))
schema.assertValid(e.parse(sys.argv[1]))
""", str(out/'钢琴弹唱谱.musicxml')],check=True)
    subprocess.run([os.environ['CHROME'], str(engrave.HERE/'browser.py'), str(out)], check=True)
    audio = render(out,s,a,release or Path(os.environ['ROOT'])/'主机回传/乐谱',Path(os.environ['AUDIO']))
    save(out/'audio.json',dict(song=s.song, midi=midi, audio=audio, physical=checks,
         input_sha256=sha256(path.read_bytes()).hexdigest(), arrangement_sha256=s.arrangement_sha256,
         musicxml_schema='4.0'))
    proof.audit_pdf(out)


def verify(folder):
    row=json.loads((folder/'audit.json').read_bytes())
    for ext in ('.pdf','.mp3','.mid','.mxl','.musicxml'):
        f=folder/('钢琴弹唱谱'+ext)
        if sha256(f.read_bytes()).hexdigest()!=row['files'][ext]['sha256']:
            raise ValueError(f'验收后文件变化 {f}')
    audio, geom, midi, xml = (row[k] for k in ('audio','geometry','midi','xml'))
    if (row['physical']['errors'] or row['physical']['gate_errors'] or row['physical']['mud']
            or row['musicxml_schema']!='4.0' or xml['differences'] or midi['differences']
            or xml['piano'] != midi['notes'] or midi['max_error_ms']>1 or row['pages']!=len(row['page_checks'])
            or row['collisions'] or row['missing_glyphs'] or row['pdf_min_staff_mm'] < 6
            or geom['barError']>.2 or geom['minLyricPt']<9 or audio['rate']!=44100 or audio['channels']!=2
            or audio['bitrate']!=320000 or audio['peak']>.92 or audio['dBTP']> -1.5
            or not -20 <= audio['LUFS'] <= -18 or audio['mix_peak']>=1
            or len(audio['four_tracks'])!=4 or set(audio['four_tracks'].values())!={audio['frames']}
            or any(w['pcm_peak'] or w['guard_right'] or w['interior_peak']>1e-4 for w in audio['windows'])
            or not audio['attacks'] or any(a['lag'] or a['corr']<.95 or a['first_sample']<=0 for a in audio['attacks'])):
        raise ValueError(f'成品验收失败 {folder}')
    return row


def recheck_attacks(path, *, release=None):
    """Reconstruct the pre-encode master and compare every post-rest attack with the final file."""
    from accompaniment_analysis import SongClock
    from piano_v2_audio import (audit_attacks, decode, frame, inspect_quiet, limit,
                                performance, rest_frames, synthesize)
    row = verify(path)
    s,a = unpack(path.parent.parent/(path.name+'.json.gz'))
    clock = SongClock(s.accepted_vocal_project)
    audio = row['audio']
    env = Path(os.environ['AUDIO'])
    sf = env/'share/fluidr3/usr/share/sounds/sf2/FluidR3_GM.sf2'
    wave = synthesize(s,a,clock,audio['frames'],env/'lib/libfluidsynth.so',sf)
    vocals = decode((release or Path(os.environ['ROOT'])/'主机回传/乐谱')/s.song/s.tracks['vocals_audio']['name'])
    pcm = limit(wave,audio['gain_db'],vocals)
    events = sorted(frame(clock,n[0]) for n in performance(s,a))
    windows = rest_frames(s,clock,len(pcm),set(events))
    if frame(clock,0)>0:
        windows.append((0,frame(clock,0)))
    decoded = decode(path/'钢琴弹唱谱.mp3')
    if (sha256(pcm).hexdigest()!=audio['pcm_sha256']
            or inspect_quiet(decoded,sorted(windows),pcm)!=audio['windows']):
        raise ValueError('重放母带或休止不相符 '+s.song)
    audio['attacks'] = audit_attacks(pcm,decoded,windows,events)
    audio['master_replayed'] = True
    save(path/'audit.json',row)
    save(path/'audio.json',{k:row[k] for k in json.loads((path/'audio.json').read_bytes())})
    print(path, len(audio['attacks']), flush=True)


def collect():
    expected=dict(measures=2365,chords=3099,sections=117,pure=4,grace=190,off_grid=2919,cues=10,tied_lyrics=2197)
    counts=Counter()
    rows={}
    for i in range(1,24):
        number=f'{i:02}'
        row=verify(Path('out')/number)
        if sha256(Path(number+'.json.gz').read_bytes()).hexdigest()!=row['input_sha256']:
            raise ValueError('输入已变更')
        counts.update({k:row['inputs'][k] for k in expected})
        rows[number]=row
    if counts!=expected or len(set(r['song'] for r in rows.values()))!=23:
        raise ValueError(counts)
    save(Path('reports.json'),dict(reports=rows, totals=counts))
    return rows


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=('build','recheck','verify','preview','publish'))
    parser.add_argument('inputs',type=Path,nargs='*')
    args=parser.parse_args()
    if args.command=='build':
        for path in args.inputs:
            build(path)
    elif args.command=='recheck':
        for path in args.inputs:
            recheck_attacks(path)
    elif args.command=='verify':
        collect()
    else:
        from pdf_delivery import publish_piano_library
        from returned_catalogue import file_digest, SNAPSHOT
        root = Path(os.environ['ROOT'])
        rows = collect()
        targets = {r['song']:(Path('out')/key,r) for key,r in rows.items()}
        before = json.loads(Path('start-remote.json').read_bytes())
        editors = json.loads(Path('editors.json').read_bytes())
        if len(editors)!=20:
            raise ValueError('右手基线数量不匹配')
        preview = args.command=='preview'
        snapshot = publish_piano_library(root,targets,editors,before['manifest'],dry_run=preview)
        blob = json.dumps(snapshot,ensure_ascii=False).encode()
        if preview:
            Path('candidate.json').write_bytes(blob)
        else:
            folder = root/'主机回传'
            for name in (SNAPSHOT,'manifest.json','全部乐谱.download.json'):
                if (folder/name).read_bytes()!=blob:
                    raise ValueError(name)
            for record in snapshot['files']:
                if file_digest(folder/record['path'])!=record['sha256']:
                    raise ValueError(record['path'])
            for name,(_,row) in targets.items():
                for ext in ('.mxl','.musicxml'):
                    source=root/'钢琴工程归档'/name/(name+'_钢琴弹唱谱'+ext)
                    if file_digest(source)!=row['files'][ext]['sha256']:
                        raise ValueError(str(source))
        print(args.command, snapshot['version'],snapshot['songs'],len(snapshot['files']),sha256(blob).hexdigest())


if __name__=='__main__':
    main()
