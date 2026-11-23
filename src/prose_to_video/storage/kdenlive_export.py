"""Portable native Kdenlive projects with original media and editable motion.

Uses the sequence-based Kdenlive 23.04+ document format (version 1.1).
Transform rectangles describe the original image in project pixels; they are
sampled adaptively so nonlinear paths stay accurate without per-frame keys.
"""
from __future__ import annotations

import hashlib
from math import cos, gcd, pi
from pathlib import Path
import shutil
from threading import Event
from time import time
from uuid import uuid4
import xml.etree.ElementTree as ET

from PySide6.QtGui import QImageReader

from prose_to_video.models.video_render import PlannedSegment, RenderPlan
from prose_to_video.pipeline.video_assembly import validate_render_plan


class KdenliveExportCanceled(Exception):
    pass


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise KdenliveExportCanceled('Kdenlive export canceled; incomplete export removed')


def _properties(element, values):
    for name, value in values.items():
        ET.SubElement(element, 'property', name=name).text = str(value)
    return element


def camera_rectangle(segment: PlannedSegment, size: tuple[int, int], frame: int):
    """Image bounds matching the renderer's crop, focal point and zoom viewport."""
    iw, ih = size
    w, h = segment.width, segment.height
    camera = segment.camera
    if camera.kind == 'Static' or segment.frames < 2:
        scale = min(w / iw, h / ih) if segment.fit_policy == 'fit' else max(w / iw, h / ih)
        return ((w - iw * scale) / 2, (h - ih * scale) / 2, iw * scale, ih * scale)
    cw = min(iw, ih * w / h)
    ch = cw * h / w
    ax = ay = .5
    if (camera.kind.startswith('zoom_in_') and '_pan_' not in camera.kind
            or camera.kind == 'zoom_out_from_focal_point'):
        ax, ay = camera.start_x, camera.start_y
    t = frame / (segment.frames - 1)
    zoom = (1 + (camera.end_zoom - 1) * (1 - cos(2 * pi * t)) / 2
            if camera.kind == 'breathe' else
            camera.start_zoom + (camera.end_zoom - camera.start_zoom) * t)
    zoom = max(1, zoom)
    x = max(0, min(1, camera.start_x + (camera.end_x - camera.start_x) * t))
    y = max(0, min(1, camera.start_y + (camera.end_y - camera.start_y) * t))
    scale = w * zoom / cw
    return (-(iw - cw) * ax * scale - w * (zoom - 1) * x,
            -(ih - ch) * ay * scale - h * (zoom - 1) * y,
            iw * scale, ih * scale)


def transform_keys(segment, size, opacity=lambda frame: 1.0, *, hold=False, frames=None,
                   required=(), cancel=None):
    """Linear keys within 0.2 project pixels / 0.001 opacity of the source path."""
    count = segment.frames if frames is None else frames

    def value(frame):
        _check_cancel(cancel)
        rect = camera_rectangle(segment, size, segment.frames - 1 if hold else frame)
        return (*rect, opacity(frame))

    keys = {frame: value(frame) for frame in {0, count - 1, *required} if 0 <= frame < count}

    def refine(a, b):
        if b - a < 2:
            return
        # Quarter points also detect a full breathing cycle whose midpoint
        # alone could otherwise hide curvature in more general motion paths.
        samples = sorted({a + (b - a) * n // 4 for n in (1, 2, 3)} - {a, b})
        for frame in samples:
            actual = value(frame)
            t = (frame - a) / (b - a)
            expected = tuple(x + (y - x) * t for x, y in zip(keys[a], keys[b]))
            if any(abs(x - y) > tolerance for x, y, tolerance in
                   zip(actual, expected, (.2, .2, .2, .2, .001))):
                mid = (a + b) // 2
                keys[mid] = value(mid)
                refine(a, mid)
                refine(mid, b)
                return

    initial = sorted(keys)
    for a, b in zip(initial, initial[1:]):
        refine(a, b)
    return ';'.join(f'{frame}=' + ' '.join(f'{number:.6f}' for number in values)
                    for frame, values in sorted(keys.items()))


def _transform(producer, keys, frames):
    effect = ET.SubElement(producer, 'filter', {'in': '0', 'out': str(frames - 1)})
    positions = [key.split('=', 1)[0] for key in keys.split(';')]
    _properties(effect, {'mlt_service': 'qtblend', 'kdenlive_id': 'qtblend',
                        'kdenlive:effectName': 'Transform', 'kdenlive:ix': 1,
                        'kdenlive:sync_in_out': 1, 'kdenlive:enabled': 1,
                        'rect': keys, 'distort': 0, 'compositing': 0,
                        # Kdenlive requires every animated parameter in an
                        # effect to share its keyframe positions, even constants.
                        'rotation': ';'.join(f'{frame}=0' for frame in positions),
                        'rotate_anchor': ';'.join(f'{frame}=0.5 0.5 0 0' for frame in positions),
                        'rotate_center': 1})


def project_xml(plan, media, sizes, title, *, cancel=None):
    """Construct native bin, dual-playlist tracks, sequence and project wrapper."""
    settings = plan.settings
    frames = plan.segments[-1].end_frame
    sequence_id = '{' + str(uuid4()) + '}'
    document_id = sequence_id
    root = ET.Element('mlt', {'LC_NUMERIC': 'C', 'producer': 'main_bin',
                              'version': '7.24.0'})
    divisor = gcd(settings.width, settings.height)
    ET.SubElement(root, 'profile', {'description': f'{title} — {settings.frame_rate} fps',
        'width': str(settings.width), 'height': str(settings.height),
        'frame_rate_num': str(settings.frame_rate), 'frame_rate_den': '1',
        'progressive': '1', 'sample_aspect_num': '1', 'sample_aspect_den': '1',
        'display_aspect_num': str(settings.width // divisor),
        'display_aspect_den': str(settings.height // divisor), 'colorspace': '709'})
    background = ET.SubElement(root, 'producer', id='black_track', **{'in': '0', 'out': str(frames - 1)})
    _properties(background, {'resource': settings.background_color, 'mlt_service': 'color',
        'length': frames, 'eof': 'pause', 'mlt_image_format': 'rgba',
        'kdenlive:playlistid': 'black_track', 'set.test_audio': 1})
    bin_entries = []
    base_entries = []
    overlay_entries = []
    control_ids = {}
    clip_effects = {}

    def image_producer(identifier, segment, name, length, keys, bin_id):
        control_id = control_ids.setdefault(bin_id, '{' + str(uuid4()) + '}')
        producer = ET.SubElement(root, 'producer', id=identifier, **{'in': '0', 'out': str(length - 1)})
        _properties(producer, {'resource': media[segment.source_path], 'mlt_service': 'qimage',
            'length': length, 'eof': 'pause', 'ttl': length, 'aspect_ratio': 1,
            'kdenlive:id': bin_id, 'kdenlive:clipname': name,
            'kdenlive:clip_type': 2, 'kdenlive:producer_type': 5,
            'kdenlive:control_uuid': control_id, 'kdenlive:duration': length,
            'kdenlive:folderid': '-1', 'set.test_audio': 1})
        if keys is not None:
            # Timeline effects belong on the entry (the MLT cut producer),
            # rather than its parent media producer, so Kdenlive retains them.
            clip_effects[identifier] = (keys, length)
        return producer

    for i, segment in enumerate(plan.segments):
        _check_cancel(cancel)
        bin_id = str(i + 2)
        bin_producer = f'image_bin_{i}'
        clip = f'image_timeline_{i}'
        name = f'Scene {i + 1:03d}'
        image_producer(bin_producer, segment, name, segment.frames, None, bin_id)
        bin_entries.append((bin_producer, segment.frames))
        d = segment.transition_frames
        fading = i > 0 and d > 0 and segment.transition == 'Fade through black'
        opacity = (lambda frame, d=d: max(0, min(1, 2 * frame / d - 1))) if fading else lambda frame: 1
        keys = transform_keys(segment, sizes[segment.source_path], opacity,
            required=(d // 2, d) if fading else (), cancel=cancel)
        image_producer(clip, segment, name, segment.frames, keys, bin_id)
        base_entries.append((segment.start_frame, clip, segment.frames, bin_id))
        if i and d and segment.transition in {'Crossfade', 'Fade through black'}:
            previous = plan.segments[i - 1]
            overlay = f'transition_{i}'
            overlay_bin = f'transition_bin_{i}'
            overlay_id = str(len(plan.segments) + i + 2)
            opacity = ((lambda frame, d=d: max(0, 1 - 2 * frame / d)) if fading
                       else (lambda frame, d=d: 1 - frame / d))
            keys = transform_keys(previous, sizes[previous.source_path], opacity, hold=True,
                                  frames=d, required=(d // 2,), cancel=cancel)
            image_producer(overlay_bin, previous, f'Outgoing transition {i:03d}', d, None, overlay_id)
            bin_entries.append((overlay_bin, d))
            image_producer(overlay, previous, f'Outgoing transition {i:03d}', d, keys, overlay_id)
            overlay_entries.append((segment.start_frame, overlay, d, overlay_id))

    audio_id = str(2 * len(plan.segments) + 3)
    audio = ET.SubElement(root, 'chain', id='narration', out=str(frames - 1))
    _properties(audio, {'resource': media[plan.audio_path], 'mlt_service': 'avformat',
        'length': frames, 'eof': 'pause', 'video_index': -1, 'set.test_image': 1,
        'kdenlive:id': audio_id, 'kdenlive:clipname': Path(plan.audio_path).name,
        'kdenlive:clip_type': 1, 'kdenlive:producer_type': 1,
        'kdenlive:control_uuid': '{' + str(uuid4()) + '}', 'kdenlive:folderid': '-1'})
    bin_entries.append(('narration', frames))

    def track(identifier, name, entries, audio=False):
        playlist = ET.SubElement(root, 'playlist', id=identifier + '_a')
        if audio:
            _properties(playlist, {'kdenlive:audio_track': 1})
        position = 0
        for start, producer, length, clip_id in entries:
            if start > position:
                ET.SubElement(playlist, 'blank', length=str(start - position))
            entry = ET.SubElement(playlist, 'entry', producer=producer, **{'in': '0', 'out': str(length - 1)})
            _properties(entry, {'kdenlive:id': clip_id})
            if producer in clip_effects:
                _properties(entry, {'kdenlive:activeeffect': 0})
                _transform(entry, *clip_effects[producer])
            position = start + length
        other = ET.SubElement(root, 'playlist', id=identifier + '_b')
        if audio:
            _properties(other, {'kdenlive:audio_track': 1})
        tractor = ET.SubElement(root, 'tractor', id=identifier, **{'in': '0', 'out': str(frames - 1)})
        _properties(tractor, {'kdenlive:track_name': name, 'kdenlive:timeline_active': 1,
                             'kdenlive:trackheight': 80})
        if audio:
            _properties(tractor, {'kdenlive:audio_track': 1})
        for suffix in ('_a', '_b'):
            ET.SubElement(tractor, 'track', producer=identifier + suffix, hide='video' if audio else 'audio')

    track('audio_track', 'Narration', [(0, 'narration', frames, audio_id)], audio=True)
    track('video_track', 'Stills and camera motion', base_entries)
    if overlay_entries:
        track('outgoing_track', 'Outgoing transition holds', overlay_entries)
    track_ids = ['audio_track', 'video_track'] + (['outgoing_track'] if overlay_entries else [])
    sequence = ET.SubElement(root, 'tractor', id=sequence_id, **{'in': '0', 'out': str(frames - 1)})
    _properties(sequence, {'kdenlive:uuid': sequence_id, 'kdenlive:id': 1,
        'kdenlive:control_uuid': sequence_id,
        'kdenlive:clipname': title, 'kdenlive:producer_type': 17, 'kdenlive:clip_type': 0,
        'kdenlive:duration': frames, 'kdenlive:maxduration': frames,
        'kdenlive:sequenceproperties.documentuuid': document_id,
        'kdenlive:sequenceproperties.activeTrack': 1,
        'kdenlive:sequenceproperties.tracksCount': len(track_ids),
        'kdenlive:sequenceproperties.tracks': len(track_ids),
        'kdenlive:sequenceproperties.hasAudio': 1, 'kdenlive:sequenceproperties.hasVideo': 1,
        'kdenlive:sequenceproperties.zonein': 0, 'kdenlive:sequenceproperties.zoneout': frames,
        'kdenlive:sequenceproperties.position': 0, 'kdenlive:sequenceproperties.groups': '[]'})
    ET.SubElement(sequence, 'track', producer='black_track')
    for index, identifier in enumerate(track_ids, 1):
        ET.SubElement(sequence, 'track', producer=identifier)
        transition = ET.SubElement(sequence, 'transition')
        _properties(transition, {'a_track': 0, 'b_track': index,
            'mlt_service': 'mix' if index == 1 else 'qtblend', 'always_active': 1,
            'internal_added': 237, **({'sum': 1, 'accepts_blanks': 1} if index == 1 else {})})
    main_bin = ET.SubElement(root, 'playlist', id='main_bin')
    _properties(main_bin, {'kdenlive:docproperties.version': '1.1',
        'kdenlive:docproperties.patchversion': 1,
        'xml_retain': 1,
        'kdenlive:docproperties.documentid': int(time() * 1000),
        'kdenlive:docproperties.uuid': document_id,
        'kdenlive:docproperties.activetimeline': sequence_id,
        'kdenlive:docproperties.opensequences': sequence_id,
        'kdenlive:docproperties.audioChannels': 2,
        'kdenlive:docproperties.compositing': 1, 'kdenlive:docproperties.enableproxy': 0})
    for producer, length in [*bin_entries, (sequence_id, frames)]:
        ET.SubElement(main_bin, 'entry', producer=producer, **{'in': '0', 'out': str(length - 1)})
    wrapper = ET.SubElement(root, 'tractor', id='project', **{'in': '0', 'out': str(frames - 1)})
    _properties(wrapper, {'kdenlive:projectTractor': 1})
    ET.SubElement(wrapper, 'track', producer=sequence_id, **{'in': '0', 'out': str(frames - 1)})
    ET.indent(root)
    return ET.ElementTree(root)


def export_kdenlive(plan: RenderPlan, directory: Path, *, cancel: Event | None = None,
                    progress=lambda message: None) -> Path:
    """Write a new self-contained export; never overwrite any existing directory."""
    report = validate_render_plan(plan)
    if not report.ready:
        raise ValueError('; '.join(issue.message for issue in report.issues if issue.severity == 'error'))
    if any(s.asset_kind != 'still' for s in plan.segments):
        raise ValueError('Kdenlive export requires selected still images')
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    try:
        (directory / 'media').mkdir()
        media, sizes = {}, {}

        def copy(source, relative, fingerprint):
            _check_cancel(cancel)
            digest = hashlib.sha256()
            with Path(source).open('rb') as incoming, (directory / relative).open('xb') as outgoing:
                while block := incoming.read(1024 * 1024):
                    _check_cancel(cancel)
                    outgoing.write(block)
                    digest.update(block)
            if digest.hexdigest() != fingerprint:
                raise ValueError(f'Source media changed; retry export: {Path(source).name}')
            media[source] = relative

        for index, segment in enumerate(plan.segments, 1):
            progress(f'Copying still {index} of {len(plan.segments)}')
            if segment.source_path not in media:
                relative = f'media/still_{index:04d}{Path(segment.source_path).suffix.lower()}'
                copy(segment.source_path, relative, segment.source_fingerprint)
                image = QImageReader(str(directory / relative)).read()
                if image.isNull():
                    raise ValueError(f'Cannot read selected still: {segment.source_path}')
                sizes[segment.source_path] = (image.width(), image.height())
        progress('Copying narration')
        copy(plan.audio_path, f'media/narration{Path(plan.audio_path).suffix.lower()}', plan.audio_fingerprint)
        progress('Writing editable camera motion and timeline')
        path = directory / f'{directory.name}.kdenlive'
        project_xml(plan, media, sizes, Path(plan.audio_path).stem, cancel=cancel).write(
            path, encoding='utf-8', xml_declaration=True)
        _check_cancel(cancel)
        return path
    except BaseException:
        shutil.rmtree(directory)
        raise
