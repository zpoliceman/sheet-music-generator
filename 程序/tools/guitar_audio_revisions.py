"""Reconcile the immutable first release with a velocity-only guitar revision."""
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path

import mido

ROLES = ('guitar_midi', 'guitar_audio')
ROLES_V1 = ROLES
AUDIO_ROLES_V2 = ('guitar_audio', 'original_audio', 'vocals_audio', 'accompaniment_audio')
ROLES_V2 = ('guitar_midi', *AUDIO_ROLES_V2)
PREVIOUS = '8499fdd39f2acdd87f603f65e50e54adce5461badd72db6f8f327b7bca245ecc'
BASE_AUDIO_V2 = 'f19d62361991361152ed91a098c5b5b6a2eda4ccc3dfc189e5b45cb5e2e812c1'
V2_MIDI_DIGEST = 'ae388eee32d93a607c28331807c8794741766da58faf08307f41ee4671871ec1'
LEDGER = 'guitar_audio_revisions.json'
BASE = '90a4f59a22e77fe59166262349fa40cedbd94c5487fb1bf734021066ec31aa64'


# Independently computed from the 24 MIDI and audio pairs in BASE. Even a
# re-sealed ledger must reproduce these exact original events and digests.
BASE_EVENTS = 'bd9f3ae77c61610fddec824fd26ee55a25e0e1b5f93b5f7eea819ff76efabd20'


def baseline(rows):
    return checksum({s:{k:r[k] for k in ('notes','old','events_sha256')} for s,r in rows.items()})


def events(data):
    midi = mido.MidiFile(file=BytesIO(data))
    velocities = []
    tracks = []
    for track in midi.tracks:
        messages = []
        for msg in track:
            if msg.type == 'note_on' and msg.velocity:
                velocities.append(msg.velocity)
                msg = msg.copy(velocity=1)
            messages.append([msg.time, msg.bytes()])
        tracks.append(messages)
    return [midi.type, midi.ticks_per_beat, tracks], velocities


def event_hash(sequence):
    return sha256(json.dumps(sequence, separators=(',', ':')).encode()).hexdigest()


def compare(old, new):
    before, v1 = events(old)
    after, v2 = events(new)
    if not v1 or before != after or len(v1) != len(v2):
        raise ValueError('吉他 MIDI 去起音力度后事件序列不同')
    return dict(notes=len(v1), events_sha256=event_hash(before)), v1, v2


def checksum(payload):
    return sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def seal(previous, rows):
    from score_audio_delivery import PLAYBACK_DYNAMICS_VERSION
    body = dict(version=1, playback=PLAYBACK_DYNAMICS_VERSION, previous_digest=previous, songs=rows)
    return dict(body, sha256=checksum(body))


def seal_v2(previous, rows):
    from score_audio_delivery import PLAYBACK_DYNAMICS_VERSION, MP3_ENCODING_VERSION
    body = dict(version=2, base_digest=BASE, previous_digest=previous,
                playback=PLAYBACK_DYNAMICS_VERSION, encoding=MP3_ENCODING_VERSION, songs=rows)
    return dict(body, sha256=checksum(body))


def verify(ledger, files, root, *, fallback_root=None, check_cbr=True):
    """Validate the live bytes before allowing any old hash to stand for a new one."""
    rows = ledger['songs']
    v2 = ledger.get('version') == 2
    roles = ROLES_V2 if v2 else ROLES
    expected = seal_v2(PREVIOUS, rows) if v2 else seal(BASE, rows)
    if ledger != expected or len(rows) != 24 or sum(r['notes'] for r in rows.values()) != 32660:
        raise ValueError('吉他修订账本版本、摘要或曲库范围不符')
    for row in rows.values():
        if any(set(row[k]) != set(roles) for k in ('old', 'new')):
            raise ValueError('修订角色不完整')
    if v2:
        if baseline(rows) != BASE_AUDIO_V2:
            raise ValueError('五角色历史摘要不符')
        if checksum({s:r['new']['guitar_midi'] for s,r in rows.items()}) != V2_MIDI_DIGEST:
            raise ValueError('吉他 MIDI 字节已改变')
    original = {s:dict(r, old={k:r['old'][k] for k in ROLES}) for s,r in rows.items()}
    if baseline(original) != BASE_EVENTS:
        raise ValueError('吉他修订的旧文件或原始事件摘要不符')
    current = {(f['song'], f['role']): f for f in files}
    if len(current) != len(files):
        raise ValueError('清单角色重复')
    for song, row in rows.items():
        for role in roles:
            item = current.get((song, role))
            if not item or row['old'][role] == row['new'][role]:
                raise ValueError(f'{song} 缺少有效的吉他声音替换')

            base = Path(root).resolve()
            path = (base/item['path']).resolve()
            if v2 and role == 'guitar_midi' and fallback_root is not None and not path.exists():
                base = Path(fallback_root).resolve()
                path = (base/item['path']).resolve()
            if not path.is_relative_to(base) or item['sha256'] != row['new'][role]:
                raise ValueError(f'{song} 修订摘要与清单不符')
            raw = path.read_bytes()
            if sha256(raw).hexdigest() != item['sha256']:
                raise ValueError(f'{song} 修订文件损坏')
            if v2 and check_cbr and role in AUDIO_ROLES_V2:
                from score_audio_delivery import validate_mp3_cbr_stream
                validate_mp3_cbr_stream(path)
            if role == 'guitar_midi':
                sequence, velocities = events(raw)
                if event_hash(sequence) != row['events_sha256'] or len(velocities) != row['notes']:
                    raise ValueError(f'{song} 修订事件摘要不符')
    return rows


def installed(root, manifest, received):
    path = Path(root)/'maintained'/LEDGER
    ledger = manifest.get('guitar_audio_revisions')
    if path.exists():
        local = json.loads(path.read_bytes())
        if ledger is not None and ledger != local:
            raise ValueError('本机和清单的吉他修订账本不一致')
        ledger = local
    if ledger is None:
        return {}
    return verify(ledger, manifest['files'], received)


def historical(item, revisions):
    song, role = item['song'], item['role']
    if song in revisions and role in revisions[song]['old']:
        return dict(item, sha256=revisions[song]['old'][role])
    return item
