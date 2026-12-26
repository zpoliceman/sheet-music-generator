"""Read-only, release-bound piano inputs. No printing or editor entry points.

Ticks are performance ticks, seconds are absolute recording seconds. MIDI file
time is elapsed time since tick zero. No quantisation of the accepted voice.
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path

import mido

from accompaniment_analysis import SongClock
from score_export import PPQ

ROOT = Path(__file__).resolve().parents[2]
AUDIT = Path("maintained/Stage4b_正式发布审计.json")
ACTIVE = Path("maintained/release_v31_arm4_evidence/right_hand_bindings.json")
RECEIVED = Path("成品乐谱/服务器回传")
INSTALLED = Path("程序/HTML/runtime/default_right_hand_sources")
SOUND_FIELDS = ("root_pc", "quality", "bass_pc", "sounding_name")


class PianoClock(SongClock):
    @property
    def audio_origin_seconds(self):
        # The audio export may include pre-roll. Here we want tick zero itself.
        return self.seconds(0)


@dataclass(frozen=True)
class PianoSongSource:
    song: str
    binding: dict
    accepted_vocal_project: dict
    actual_measure_timeline: list
    harmony_v2: dict
    instrumental_arrangement_v2: dict
    clock: PianoClock
    clipped_sections: list
    midi: dict
    shared_analysis: dict = field(default_factory=dict)

    guitar_actions_v38: list = field(default_factory=list)
    protocol_leads: list = field(default_factory=list)
    guitar_performance_v311: dict | None = None

    @property
    def accompaniment_v38(self):
        return self.instrumental_arrangement_v2['replay']['evidence'].get('accompaniment_v38',{})

    @property
    def audio_origin_seconds(self):
        return self.clock.seconds(0)

    @property
    def score_end_tick(self):
        return self.clock.total_ticks

    @property
    def chords(self):
        return [e for m in self.harmony_v2["measures"] for e in m["events"]]

    @property
    def gate(self):
        return self.instrumental_arrangement_v2["replay"]["evidence"]["gate"]

    @property
    def polyphonic_ir(self):
        return self.instrumental_arrangement_v2["replay"]["evidence"]["melody"]["polyphonic_ir"]

    @property
    def motif_voices(self):
        return self.polyphonic_ir.get("motif_voices", [])

    @property
    def sections(self):
        return self.polyphonic_ir["sections"]

    @property
    def pure_strum_sections(self):
        return self.instrumental_arrangement_v2["pure_strum_sections"]

    def summary(self):
        v = self.accepted_vocal_project
        events = v["events"]
        return dict(song=self.song, mode=self.binding["mode"], measures=len(self.actual_measure_timeline),
                    chords=len(self.chords), sections=len(self.sections), pure=len(self.pure_strum_sections),
                    clipped=len(self.clipped_sections), events=len(events),
                    grace=sum(bool(e.get("grace")) for e in events),
                    off_grid=sum(1 for e in events if e["pitch_midi"] is not None and not e.get("grace")
                                 and (e["start_tick"] % 120 or e["duration_ticks"] % 120)),
                    cues=len(v.get("unpitched_lyric_cues", [])),
                    tied_lyrics=sum(1 for e in events if e.get("lyric") and "stop" in e["ties"]),
                    origin=self.audio_origin_seconds, end=self.score_end_tick, **self.midi)


def _checked(path, expected):
    data = path.read_bytes()
    if sha256(data).hexdigest() != expected:
        raise ValueError(f"发布摘要不匹配 {path}")
    return data


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def manifest_path(received):
    download = received / '全部乐谱.download.json'
    primary = received / '全部乐谱.json'
    if primary.is_file() and download.is_file() and primary.read_bytes() != download.read_bytes():
        raise ValueError('两份正式清单不一致')
    return download if download.is_file() else primary


def _catalog(root=ROOT, *, revisions=None, published_root=None, audit_root=None, source_root=None):
    received = Path(published_root or Path(root)/RECEIVED).resolve()
    root = Path(audit_root or root).resolve()
    audit = json.loads((root / AUDIT).read_bytes())
    rows = audit["release"]["songs"]
    path = manifest_path(received)
    raw = path.read_bytes()
    manifest = json.loads(raw)
    if manifest.get("version") == 3:
        import sys
        desktop = str(Path(__file__).resolve().parents[1]/'desktop')
        if desktop not in sys.path:
            sys.path.insert(0, desktop)
        from returned_catalogue import validate_snapshot
        validate_snapshot(manifest)
        import guitar_audio_revisions as revision
        active_revisions = revision.installed(root, manifest, received)
        if revisions is not None:
            revisions.update(active_revisions)
        # Validate the full live manifest first. The historical audit covers a fixed cohort.
        cohort = {row["song"] for row in rows}
        historical = [f for f in manifest["files"] if f["song"] in cohort]
        piano = json.loads((root / "maintained/Piano_Stage4_全库审计.json").read_bytes())["reports"]
        scores = {row["song"]: row["files"] for row in piano.values()}
        if scores.keys() != cohort or len(historical) != 10 * len(cohort):
            raise ValueError("历史十件套曲目不完整")
        for item in historical:
            file = received / item["path"]
            if (item["role"].startswith("piano_") and
                    scores[item["song"]][file.suffix]["sha256"] != item["sha256"]):
                raise ValueError(f"历史钢琴发布摘要不匹配 {file}")
            _checked(file, item["sha256"])
        manifest["songs"] = len(cohort)
        manifest["files"] = [dict(revision.historical(f, active_revisions), role="mix_audio" if f["role"]=="original_audio" else f["role"])
                             for f in historical if not f["role"].startswith("piano_")]
    elif sha256(raw).hexdigest() != audit["release"]["manifest"]:
        raise ValueError(f"发布摘要不匹配 {path}")
    active = json.loads(_checked(root / ACTIVE, audit["editor"]["bindings_sha256"]))
    if active["manifest_sha256"] != audit["release"]["manifest"] or active["blocked"]:
        raise ValueError("当前演奏工程未绑定到这批正式成品")
    files = {(f["song"], f["role"]): f for f in manifest["files"]}
    if (len(rows) != manifest["songs"] or len(files) != len(manifest["files"])
            or len(files) != sum(len(row["files"]) for row in rows)
            or len({row["song"] for row in rows}) != len(rows)):
        raise ValueError("安装清单与正式发布曲目数量不一致")
    for row in rows:
        song = row["song"]
        for role, ref in row["files"].items():
            item = files[song, role]
            if (item["sha256"] != ref["sha256"] or
                    item["path"] != f"乐谱/{song}/{ref['name']}"):
                raise ValueError(f"{song} 的 {role} 与当前发布不匹配")
    installed = {entry["song"]: entry for entry in active["entries"].values()}
    if (set(installed) & set(active["excluded"]) or
            set(installed) | set(active["excluded"]) != {row["song"] for row in rows}):
        raise ValueError("已安装和需重建的歌曲没有完整覆盖发布清单")
    return rows, audit["protected"]["projects"], installed


def protected_project(folder, protected):
    from score_export import sha256 as file_sha256
    expected = [v for k,v in protected.items()
                if Path(k).parts[:2] == ('可编辑工程', folder.name) and k.endswith('/score/project.json')]
    digest, = expected
    candidates = [p for p in folder.glob('*/score/project.json') if file_sha256(p) == digest]
    if len(candidates) != 1:
        raise ValueError(f'{folder.name} 按审计摘要匹配到 {len(candidates)} 份工程')
    return candidates[0], digest


def bound_recording(root, folder, score, record):
    from score_export import sha256 as file_sha256
    parts = record['path'].replace(chr(92), '/').split('/')
    candidates = [score/record['path']]
    for anchor in ('可编辑工程', 'test_outputs', '原始音源'):
        if anchor in parts:
            candidates.append(root.joinpath(*parts[parts.index(anchor):]))

    def matches(path):
        return (path.suffix.lower() in ('.flac', '.wav') and path.resolve().is_relative_to(root)
                and path.is_file() and file_sha256(path) == record['sha256'])

    for paths in (candidates, folder.rglob('*')):
        for path in paths:
            if matches(path):
                return path.resolve()
    raise ValueError(f"{folder.name} 缺少匹配的无损母带 {record['sha256']}")


def _rebuild(path, raw, *, voice_policy_version="3.1", source_root=None):
    # Use the same source grid as the approved hearing decisions. No exports,
    # cache creation, Basic Pitch fallback, or editing of the installed project.
    from guitar_variable_repeat import measure_timeline
    from harmonic_drum_adaptive import print_cache_dirs, refresh_shared
    from instrumental_rhythm_v2 import prepare_default_instrumentals
    from listening_meter_projection import project_score
    from listening_score_decisions import apply_decisions

    p = json.loads(raw)
    if source_root is not None:
        # Legacy analysis can need the drum and harmony stems before deliver().
        for record in p['shared_analysis']['input_binding']['sources'].values():
            if record.get('path') and record.get('sha256'):
                record['path'] = str(bound_recording(source_root, path.parents[2], path.parent, record))
    route_path = path.parent / "guitar/repeat_plan.json"
    route = json.loads(route_path.read_bytes()) if route_path.is_file() else {}
    voice = p["accepted_vocal_project"]
    native = voice["timing"].get("measure_timeline", [])
    p["shared_analysis"] = refresh_shared(p["shared_analysis"], voice,
                                          print_cache_dirs(path.parent), require_inputs=True)
    project_score(p)
    apply_decisions(p)
    prepare_default_instrumentals(p, source_dir=path.parent, cache_dir=False, voice_policy_version=voice_policy_version,
                                  repeat_plan=dict(route, instrumental_source_timeline=native))
    return p, measure_timeline(p)


def check_midi(data, clock, bars):
    """Compare all track ends and integrate the actual tempo track in integer units."""
    midi = mido.MidiFile(file=BytesIO(data))
    if midi.type != 1 or midi.ticks_per_beat != PPQ:
        raise ValueError("正式 MIDI 格式或每拍 tick 数不符")
    meters, changes = [], []
    for i, track in enumerate(midi.tracks):
        tick = 0
        for msg in track:
            tick += msg.time
            if msg.type in ("time_signature", "set_tempo") and i:
                raise ValueError("非时钟轨出现拍号或变速")
            if msg.type == "time_signature":
                meters.append((tick, msg.numerator, msg.denominator))
            if msg.type == "set_tempo":
                changes.append((tick, msg.tempo))
        if tick != clock.total_ticks:
            raise ValueError(f"MIDI 第 {i} 轨的曲终 {tick} 与谱面 {clock.total_ticks} 不符")
    expected = []
    for b in bars:
        if not expected or expected[-1][1:] != tuple(b["meter"]):
            expected.append((b["start_tick"], *b["meter"]))
    if meters != expected or not changes or changes[0][0] != 0:
        raise ValueError("正式 MIDI 拍号变化或起始速度不符")

    ticks, elapsed, tempos = [0], [0], [500000]
    for tick, tempo in changes:
        elapsed.append(elapsed[-1] + (tick - ticks[-1]) * tempos[-1])
        ticks.append(tick)
        tempos.append(tempo)

    def seconds(t):
        i = bisect_right(ticks, t) - 1
        return (elapsed[i] + (t - ticks[i]) * tempos[i]) / (PPQ * 1_000_000)

    # The difference of two piecewise-linear maps peaks at a breakpoint.
    points = set(ticks) | {b["end_tick"] for b in bars}
    points.update((q - clock.origin) * PPQ for q in clock.mapping.quarters)
    duration = seconds(clock.total_ticks)
    zero = clock.seconds(0)
    errors = [(abs(clock.seconds(t) - zero - seconds(t)) * 1000, t)
              for t in points if 0 <= t <= clock.total_ticks]
    peak, at = max(errors)
    if peak > .1 + 1e-9:
        raise ValueError(f"MIDI 与演奏时钟在 {at} tick 相差 {peak:.6f} ms")
    return dict(meters=meters, duration_seconds=duration, max_error_ms=peak,
                end_error_ms=abs(clock.seconds(clock.total_ticks) - zero - duration) * 1000)


def _harmony(plan, bars, end):
    measures = []
    cursor = 0
    for i, (m, b) in enumerate(zip(plan["measures"], bars, strict=True), 1):
        start, stop = b["start_tick"], b["end_tick"]
        if (start != cursor or stop <= start or b["number"] != i or m["play_measure"] != i
                or (m["start_tick"], m["end_tick"]) != (start, stop)):
            raise ValueError(f"和弦与第 {i} 个演奏小节边界不一致")
        events = []
        for row in m["events"]:
            a, z = start + row["at"], start + row["end_at"]
            if not start <= a < z <= stop or (events and a < events[-1]["end_tick"]):
                raise ValueError(f"第 {i} 小节和弦越界或重叠")
            events.append(dict({k: row[k] for k in SOUND_FIELDS}, chord_id=row["chord_id"],
                               start_tick=a, end_tick=z, measure=i, at=row["at"], end_at=row["end_at"]))
        measures.append(dict(m, events=events))
        cursor = stop
    if cursor != end:
        raise ValueError("演奏路线与认可人声曲终不符")
    return dict(version=plan["version"], measures=measures, key_segments=plan["key_segments"],
                boundaries=plan["boundaries"], source_digest=plan["digest"])


def _clip(rows, clock):
    """Intersect both tick and recording-time evidence. Never clamp an empty tail into a note."""
    lo, hi = clock.seconds(0), clock.seconds(clock.total_ticks)
    for row in rows:
        row = dict(row)
        if "end_tick" in row:
            a, b = max(row["start_tick"], 0), min(row["end_tick"], clock.total_ticks)
            if a >= b:
                continue
            row.update(start_tick=a, end_tick=b)
            if "duration_ticks" in row:
                row["duration_ticks"] = b - a
        for prefix in ("", "source_"):
            left, right = prefix + "start_seconds", prefix + "end_seconds"
            if right in row:
                row[left], row[right] = max(lo, row[left]), min(hi, row[right])
                if row[right] <= row[left]:
                    break
                if "duration_seconds" in row:
                    row["duration_seconds"] = row[right] - row[left]
            elif left in row and not lo <= row[left] < hi:
                break
        else:
            yield row


def _instrumental(arr, clock, *, bound_analysis=None):
    evidence = arr["replay"]["evidence"]
    melody, gate = evidence["melody"], evidence["gate"]
    ir = melody["polyphonic_ir"]
    from accompaniment_policy import KEY, uses_vocal_strum, uses_transcribed_strum
    empty_vocal = (KEY in arr and uses_vocal_strum(arr[KEY]) and evidence.get(KEY)==arr[KEY]
                   and ir.get("source_backend")=="polyphonic_v3_ymt3" and ir.get("cache_key")
                   and not any(ir[k] for k in ("lead_voice","inner_voices","bass_voice","motif_voices")))
    if arr["status"] != "rebuilt" or (not ir["sections"] and not empty_vocal) or not (ir.get("cache_sha256") or
            (bound_analysis and ir.get("source_backend") == "polyphonic_v3_basic_pitch"
             and bound_analysis == _digest(ir))):
        raise ValueError("缺少已绑定的多声部器乐证据")
    clipped = [dict(section_id=s["section_id"], original=(s["start_tick"], s["end_tick"]),
                    intersection=(max(0, s["start_tick"]), min(clock.total_ticks, s["end_tick"])))
               for s in ir["sections"] if s["start_tick"] < 0 or s["end_tick"] > clock.total_ticks]
    # All objects here belong to this private deserialisation. Digest fields
    # identify the upstream evidence before clipping, not a replay certificate.
    transcribed = uses_transcribed_strum(arr.get(KEY))
    if transcribed:
        from strum_effective_gate import validate
        if validate(evidence)!=validate(arr):
            raise ValueError('钢琴与吉他有效门控不符')
    for obj in ((arr,) if transcribed else (gate,arr)):
        for k in obj:
            if k.endswith("_intervals"):
                obj[k] = list(_clip(obj[k], clock))
    if not transcribed:
        gate["texture_attacks"] = [t for t in gate["texture_attacks"]
                                   if clock.seconds(0) <= t < clock.seconds(clock.total_ticks)]
    for obj, fields in ((ir, ("sections", "lead_voice", "inner_voices", "bass_voice",
                              "artifacts", "verified_lead_attacks")),
                        (melody, ("notes", "verified_lead_attacks")),
                        (arr, ("pure_strum_sections", "pure_strum_diagnostics", "pre_classification_leads"))):
        for key in fields:
            obj[key] = list(_clip(obj[key], clock))
    # Previous guitar actions and chord shapes have no role in a piano input.
    if ir.get('voice_policy_version') == '3.3':
        from accompaniment_policy import validate_motifs
        motifs = []
        for phrase in _clip(ir['motif_voices'], clock):
            events = list(_clip(phrase['events'], clock))
            if events:
                motifs.append(dict(phrase, events=events))
        ir['motif_voices'] = motifs
        validate_motifs(ir)
    arr["replay"] = dict(evidence=evidence)
    return clipped


def iter_song_sources(root=ROOT, *, song=None, published_root=None, audit_root=None, source_root=None):
    """Stream the library in release order. Reject mismatches, including stale installed files."""
    root = Path(root)
    revisions = {}
    received = Path(published_root or root/RECEIVED)
    audit = Path(audit_root or root)
    sources = Path(source_root or root).resolve()
    rows, protected, installed = _catalog(root, revisions=revisions, published_root=received, audit_root=audit)
    if song is not None:
        rows = [s for s in rows if s["song"] == song]
        if not rows:
            raise KeyError(song)
    for s in rows:
        title, files = s["song"], s["files"]
        path, source_sha = protected_project(sources / "可编辑工程" / title, protected)
        raw = _checked(path, source_sha)
        pdf = files["guitar_pdf"]["sha256"]
        folder = received / "乐谱" / title
        _checked(folder / files["guitar_pdf"]["name"], pdf)
        midi = files["guitar_midi"]
        live = revisions[title]['new']['guitar_midi'] if title in revisions else midi["sha256"]
        data = _checked(folder / midi["name"], live)
        binding = dict(source_sha256=source_sha, midi_sha256=midi["sha256"], pdf_sha256=pdf)
        if title in installed:
            entry = installed[title]
            folder = audit / INSTALLED / entry["version"]
            identity = json.loads((folder / "身份.json").read_bytes())
            if ((identity["song"], identity["source"], identity["pdf"]) != (title, source_sha, pdf)
                    or (entry["source_hash"], entry["pdf_hash"], entry["prepared_sha256"],
                        entry["route_sha256"]) != (source_sha, pdf, s["prepared"], s["route"])):
                raise ValueError(f"{title} 的在用工程与发布记录不符")
            prepared = folder / "prepared"
            project = json.loads(_checked(prepared / "project.json", s["prepared"]))
            plan = json.loads(_checked(prepared / "guitar/repeat_plan.json", s["route"]))
            bars = plan["actual_measure_timeline"]
            # Frozen reading routes may omit this optional cross-reference.
            # Their exact bytes and their measure boundaries are still checked.
            if ("prepared_harmony_digest" in plan
                    and plan["prepared_harmony_digest"] != project["harmony_v2"]["digest"]):
                raise ValueError(f"{title} 演奏路线与和弦摘要不符")
            binding.update(mode="installed", prepared_sha256=s["prepared"], route_sha256=s["route"])
        else:
            project, bars = _rebuild(path, raw, source_root=sources if source_root else None)
            binding.update(mode="rebuilt")
        yield _source(title, project, bars, binding, data)


def replay_input_digest(analysis,harmony,report,ir,sections,pure):
    from accompaniment_policy import KEY, uses_precise_plan

    parts = [analysis,harmony,report['pre_classification_leads'],
             report['replay']['evidence']['melody']['notes'],ir['inner_voices'],sections,pure]
    if uses_precise_plan(report.get(KEY)) and report.get('vocal_strum_transitions'):
        parts.append(report['vocal_strum_transitions'])
    return _digest(parts)


def guitar_source_actions(guitar, *, precise=False):
    from accompaniment_policy import uses_v310_plan, uses_v311_plan, uses_v312_plan

    by_id = {n['id']:n for n in guitar['notes']}
    fine = uses_v310_plan(guitar.get('default_right_hand_policy_version'))
    protocol8 = uses_v311_plan(guitar.get('default_right_hand_policy_version'))
    portable = uses_v312_plan(guitar.get('default_right_hand_policy_version'))
    if portable:
        from piano_original_v38 import piano_source_guitar_action, piano_source_guitar_row
    windows = {b['measure']:b['ranges'] for b in guitar['default_right_hand_plan']['bar_assignments']
               if b['realization_kind']=='transcribed_strum'} if precise else {}
    actions = []
    for event in guitar['default_pattern_actions']:
        if portable and not piano_source_guitar_action(event):
            continue
        if event.get('realization_kind') not in ('transcribed_strum','source_picking'):
            continue
        fields = ('id','start_tick','action_span_ticks','pattern_id','realization_kind',
                  'direction','dynamic','strong','evidence_refs','source_onset_us')
        if precise:
            fields += ('strings',)
        if fine:
            fields += ('picking_grid',)
        keys = [by_id[i] for i in event.get('note_ids',())]
        if portable and not all(piano_source_guitar_row(n) for n in keys):
            continue
        row = dict({k:event[k] for k in fields if k in event},pitches=[n['pitch_midi'] for n in keys],
                   velocities=[n['velocity'] for n in keys])
        if protocol8 and event['realization_kind'] == 'source_picking':
            row.update(projection_kind='right_hand_picking',
                       note_sources=[_guitar_note_source(n, portable=portable) for n in keys])
        if precise and event['realization_kind']=='transcribed_strum' and event['pattern_id']!='INST_PURE_STRUM':
            t = event['start_tick']
            region = next((r for r in windows.get(event['measure'],()) if r[0]<=t<r[1]),None)
            if region is not None:
                row['strum_window'] = region
        actions.append(row)
    if protocol8:
        from default_guitar_song_plan_v27 import is_source_note, source_ref
        from guitar_performance_actions import effective_techniques

        for t in effective_techniques(guitar):
            n = by_id[t['to_note_id']]
            if (t.get('right_hand_reattack') is False and is_source_note(n)
                    and (not portable or all(piano_source_guitar_row(row) for row in (n, by_id[t['from_note_id']])))):
                actions.append(dict(id=n['id'], start_tick=n['start_tick'],
                                    action_span_ticks=n['end_tick']-n['start_tick'], pattern_id='SOURCE_PICKING',
                                    realization_kind='source_picking', projection_kind='left_hand_legato',
                                    picking_grid=n['picking_grid'], pitches=[n['pitch_midi']], velocities=[n['velocity']],
                                    evidence_refs=[source_ref(n)], strings=[n['string']],
                                    note_sources=[_guitar_note_source(n, technique=t, portable=portable)],
                                    source_legato_from_ref=source_ref(by_id[t['from_note_id']])))
    if protocol8:
        actions.sort(key=lambda r: r['start_tick'])
    return actions


def _guitar_note_source(note, technique=None, *, portable=False):
    record = dict(note_id=note['id'], pitch_midi=note['pitch_midi'], end_tick=note['end_tick'])
    for key in ('source_picking_ref', 'source_recovery_ref'):
        if key in note:
            record[key] = note[key]
    if technique:
        record['source_legato_ref'] = technique['source_legato_ref']
    if portable:
        record.update({k: note[k] for k in ('source_pitch_midi', 'source_octave_shift') if k in note})
    return record


def _source(title, project, bars, binding, data):
    voice = project["accepted_vocal_project"]
    clock = PianoClock(voice)
    clock.actual_measure_timeline = bars
    harmony = _harmony(project["harmony_v2"], bars, clock.total_ticks)
    report = project["instrumental_arrangement_v2"]
    from accompaniment_policy import (KEY, has_motifs, enabled, voice_for, uses_vocal_strum, uses_transcribed_strum,
                                       uses_shared_plan, uses_precise_plan, uses_v311_plan)
    evidence = report["replay"]["evidence"]
    if (enabled(report) != enabled(evidence) or report.get(KEY) != evidence.get(KEY)
            or KEY in binding and binding[KEY] != report.get(KEY)):
        raise ValueError("钢琴伴奏版本与吉他证据不符")
    if enabled(report):
        if KEY in binding:
            enabled(binding)
        binding[KEY] = report[KEY]
        if uses_vocal_strum(report[KEY]):
            from instrumental_finalization_v2 import require_project_policy
            require_project_policy(project,report[KEY])
        if has_motifs(report):
            required = voice_for(report[KEY])
            if any(x.get('voice_policy_version') != required for x in
                   (report,evidence,evidence['melody']['polyphonic_ir'])):
                raise ValueError('钢琴输入的声部版本不符')
            binding['voice_policy_version'] = required
    binding.update(voice_sha256=_digest(voice), timeline_sha256=_digest(bars),
                   harmony_digest=harmony["source_digest"], evidence_digest=report["evidence_digest"],
                   cache_sha256=report["replay"]["evidence"]["melody"]["polyphonic_ir"]["cache_sha256"])
    if uses_shared_plan(binding.get(KEY)):
        replay = project['arrangements']['guitar']['instrumental_voice_replay']
        protocol = replay['performance_protocol']
        binding.update(performance_protocol=protocol['version'],protocol_digest=protocol['digest'],
                       **{k:protocol[k] for k in ('snapshot_digest','shared_plan_digest','observations_digest',
                                                 'cleanup_digest','music_digest')})
        if uses_precise_plan(binding.get(KEY)):
            from instrumental_finalization_v2 import precise_protocol_material
            binding['protocol_material'] = precise_protocol_material(replay,protocol['fields'])
    protocol_leads = evidence['melody']['polyphonic_ir']['lead_voice'] if uses_precise_plan(binding.get(KEY)) else []
    clipped = _instrumental(report, clock, bound_analysis=binding.get("analysis_sha256"))
    if has_motifs(binding):
        ir = evidence['melody']['polyphonic_ir']
        binding['motif_sha256'] = _digest([ir['lead_voice'], ir['motif_voices']])
    if uses_transcribed_strum(binding.get(KEY)):
        from piano_v2_stage import action_rows
        binding.update(effective_gate_digest=evidence['effective_gate_digest'],
                       gate_adjustments_digest=evidence['gate_adjustments_digest'],
                       strum_actions_digest=_digest(action_rows(report['strum_groups'])))
    elif binding.get("full_recording"):
        # Preserve real silent audio past the last printed measure. It carries no score notes.
        report["replay"]["evidence"]["gate"]["rest_intervals"] = binding["recording_rests"]
    timing = check_midi(data, clock, bars)
    analysis = project["shared_analysis"]
    features = {key: analysis[key] for key in ("measure_textures", "sections", "phrase_harmony_plan",
                                               "harmony_windows") if key in analysis}
    if uses_shared_plan(binding.get(KEY)):
        features['sections'] = evidence['accompaniment_v38']['plan']['effective_sections']
    actions = []
    guitar_performance = None
    if uses_shared_plan(binding.get(KEY)):
        actions = guitar_source_actions(project['arrangements']['guitar'],precise=uses_precise_plan(binding.get(KEY)))
        binding['guitar_actions_v38_digest'] = _digest(actions)
        if uses_v311_plan(binding['performance_protocol']):
            guitar_performance = protocol['fields']
            if (binding['guitar_actions_v38_digest'] != binding['protocol_material']['metadata']['guitar_actions_v38_digest']
                    or _digest(binding['protocol_material']) != binding['protocol_digest']):
                raise ValueError(f"协议 {binding['performance_protocol']} 钢琴输入与原吉他演奏摘要不符")
        binding['piano_input_digest'] = replay_input_digest(features,harmony,report,ir,ir['sections'],
                                                             report['pure_strum_sections'])
    return PianoSongSource(title,binding,voice,bars,harmony,report,clock,clipped,timing,features,actions,protocol_leads,
                           guitar_performance)


def load_export_source(folder):
    """Bind an isolated worker export to its exact printed score, route, MIDI and four tracks."""
    from score_audio_delivery import delivery_parts, validate_delivery_midi, audio_frames
    from piano_v2_audio import decode
    folder = Path(folder).resolve(strict=True)
    meta = json.loads((folder / "desktop_export.json").read_bytes())
    prep = folder / "prepared"
    project = json.loads(_checked(prep / "project.json", meta["performance_sha256"]))
    plan = json.loads(_checked(prep / "guitar/repeat_plan.json", meta["route_sha256"]))
    if not meta.get("passed") or plan.get("prepared_harmony_digest", project["harmony_v2"]["digest"]) != project["harmony_v2"]["digest"]:
        raise ValueError("实印路线与和声版本不符")
    paths, hashes = {}, {}
    for entry in meta["files"]:
        role = entry.get("role")
        if not role:
            continue
        path = (folder / entry["path"]).resolve(strict=True)
        if role in paths or not path.is_relative_to(folder) or path in paths.values():
            raise ValueError("暂存角色重复或路径越界")
        _checked(path, entry["sha256"])
        paths[role], hashes[role] = path, entry["sha256"]
    audio = {"mix_audio", "vocals_audio", "guitar_audio", "accompaniment_audio"}
    if paths.keys() != audio | {"guitar_pdf", "vocal_pdf", "guitar_midi"}:
        raise ValueError("需要完整七件套")
    title = json.loads((folder / "曲谱信息.json").read_bytes())["title"]
    track, voice, bars = delivery_parts(project, print_plan=plan)
    validate_delivery_midi(paths["guitar_midi"], track, voice, bars)
    full_recording = meta.get("full_recording") is True
    frames = audio_frames(SongClock(voice), full_recording=full_recording)
    tracks = {}
    for key in sorted(audio):
        if len(decode(paths[key])) != frames:
            raise ValueError(f"{key} 与原曲时钟帧数不同")
        tracks[key] = dict(name=paths[key].name, sha256=hashes[key])
    binding = dict(mode="single", source_sha256=meta["source_sha256"], prepared_sha256=meta["performance_sha256"],
                   route_sha256=meta["route_sha256"], midi_sha256=hashes["guitar_midi"],
                   pdf_sha256=hashes["guitar_pdf"], tracks=tracks, frames=frames)
    from instrumental_arrangement_v2 import _read_bound_evidence
    from harmony_v2_guitar import _digest as harmony_digest
    report = project["instrumental_arrangement_v2"]
    evidence = report["replay"]["evidence"]
    gate, melody, _ = _read_bound_evidence(evidence, harmony_digest(project["shared_analysis"]["input_binding"]))
    if report["evidence_digest"] != evidence["digest"]:
        raise ValueError("实印声部和原曲证据的摘要不同")
    ir = melody["polyphonic_ir"]
    if not ir.get("cache_sha256"):
        # Fresh Basic Pitch jobs store their full evidence inside the signed print project.
        if ir.get("voice_policy_version") not in ("3.1", "3.2", "3.3") or not ir.get("stream_meta"):
            raise ValueError("缺少可重放的器乐声部观察")
        binding["analysis_sha256"] = _digest(ir)
    if full_recording:
        binding.update(full_recording=True, recording_rests=gate["rest_intervals"])
    return _source(title, project, bars, binding, paths["guitar_midi"].read_bytes())


def load_song_source(song, root=ROOT):
    return next(iter_song_sources(root, song=song))


if __name__ == "__main__":
    for source in iter_song_sources():
        print(json.dumps(source.summary(), ensure_ascii=False), flush=True)
