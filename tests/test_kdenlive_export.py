"""Native editable timeline, portable media, motion accuracy and failure cleanup."""
import hashlib
import math
import os
from pathlib import Path
import shutil
import subprocess
from threading import Event
import wave
import xml.etree.ElementTree as ET

import pytest
from PySide6.QtGui import QImage, QColor

from prose_to_video.models.camera_movement import CAMERA_MOVEMENT_IDS
from prose_to_video.models.video_render import PlannedSegment, RenderPlan, RenderSettings
from prose_to_video.pipeline.still_camera import still_camera
from prose_to_video.storage.kdenlive_export import (
    KdenliveExportCanceled, camera_rectangle, export_kdenlive, transform_keys)


def make_plan(root, movements=('zoom_in_pan_right', 'breathe'), transition='Cut'):
    root.mkdir(parents=True, exist_ok=True)
    image = QImage(240, 120, QImage.Format_RGB32)
    for x in range(image.width()):
        for y in range(image.height()):
            image.setPixelColor(x, y, QColor(255, x % 256, y % 256))
    path = root / 'source & image.png'
    assert image.save(str(path))
    audio = root / 'narration.wav'
    with wave.open(str(audio), 'wb') as stream:
        stream.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        stream.writeframes(b''.join(int(12000 * math.sin(i * math.tau * 440 / 8000)).to_bytes(
            2, 'little', signed=True) for i in range(8000 * len(movements))))
    settings = RenderSettings(width=160, height=90, frame_rate=12, motion_intensity='Strong')
    segments = [PlannedSegment(scene_id=f's{i}', shot_id=f's{i}', source_start=i, source_end=i + 1,
        source_path=str(path), source_fingerprint=hashlib.sha256(path.read_bytes()).hexdigest(),
        start_frame=i * 12, end_frame=(i + 1) * 12, width=160, height=90, frame_rate=12,
        fit_policy='fit', camera=still_camera(movement, settings, .1, .9, f's{i}'),
        transition=transition, transition_frames=4 if transition != 'Cut' else 0)
        for i, movement in enumerate(movements)]
    return RenderPlan(project_id='test', scope='full', mode='final', source_start=0,
        source_end=len(movements), audio_path=str(audio),
        audio_fingerprint=hashlib.sha256(audio.read_bytes()).hexdigest(),
        audio_duration=len(movements), settings=settings, segments=segments)


def props(element):
    return {p.attrib['name']: p.text for p in element.findall('property')}


@pytest.mark.parametrize('movement', CAMERA_MOVEMENT_IDS)
@pytest.mark.parametrize('size', [(90, 160), (250, 70)])
def test_editable_keys_cover_image_and_follow_source_path(tmp_path, movement, size):
    segment = make_plan(tmp_path, (movement,)).segments[0].model_copy(update={'end_frame': 601})
    keys = {int(frame): tuple(map(float, rect.split())) for frame, rect in
            (item.split('=') for item in transform_keys(segment, size).split(';'))}
    assert 0 in keys and 600 in keys
    frames = sorted(keys)
    for frame in range(601):
        a = max(k for k in frames if k <= frame)
        b = min(k for k in frames if k >= frame)
        t = (frame - a) / (b - a) if a != b else 0
        rect = tuple(x + (y - x) * t for x, y in zip(keys[a], keys[b]))
        assert rect[:4] == pytest.approx(camera_rectangle(segment, size, frame), abs=.21)
        x, y, w, h = rect[:4]
        if movement != 'static_hold':
            assert x <= .21 and y <= .21
            assert x + w >= 160 - .21 and y + h >= 90 - .21


def test_portable_separate_clips_audio_and_non_overwrite(tmp_path):
    plan = make_plan(tmp_path / 'original')
    destination = tmp_path / 'export'
    path = export_kdenlive(plan, destination)
    root = ET.parse(path).getroot()
    assert root.find('profile').attrib['frame_rate_num'] == '12'
    video = root.find("playlist[@id='video_track_a']")
    assert [e.attrib['out'] for e in video.findall('entry')] == ['11', '11']
    assert len(root.findall("playlist[@id='audio_track_a']/entry")) == 1
    assert len(root.findall("playlist/entry/filter/property[@name='rect']")) == 2
    assert props(root.find("playlist[@id='main_bin']"))['xml_retain'] == '1'
    for effect in root.findall('playlist/entry/filter'):
        values = props(effect)
        positions = lambda name: [key.split('=', 1)[0] for key in values[name].split(';')]
        assert positions('rect') == positions('rotation') == positions('rotate_anchor')
    assert len(root.findall("playlist[@id='main_bin']/entry")) == 4
    for producer in [*root.findall('producer'), *root.findall('chain')]:
        resource = props(producer).get('resource', '')
        if resource.startswith('media/'):
            assert (destination / resource).is_file()
            assert not Path(resource).is_absolute()
    before = path.read_bytes()
    with pytest.raises(FileExistsError):
        export_kdenlive(plan, destination)
    assert path.read_bytes() == before
    assert len(list((destination / 'media').iterdir())) == 2  # repeated image copied once


@pytest.mark.parametrize('failure', ['cancel', 'changed_image', 'changed_audio', 'bad_image'])
def test_failure_removes_partial_export(tmp_path, failure):
    plan = make_plan(tmp_path / 'original')
    event = Event()
    if failure == 'cancel':
        event.set()
    elif failure == 'changed_image':
        Path(plan.segments[0].source_path).write_bytes(b'changed')
    elif failure == 'changed_audio':
        Path(plan.audio_path).write_bytes(b'changed')
    else:
        Path(plan.segments[0].source_path).write_bytes(b'not an image')
        for segment in plan.segments:
            segment.source_fingerprint = hashlib.sha256(b'not an image').hexdigest()
    destination = tmp_path / 'export'
    with pytest.raises((ValueError, KdenliveExportCanceled)):
        export_kdenlive(plan, destination, cancel=event)
    assert not destination.exists()


@pytest.mark.parametrize('transition', ['Cut', 'Crossfade', 'Fade through black'])
@pytest.mark.skipif(not (shutil.which('melt-7') and shutil.which('ffmpeg')), reason='MLT/FFmpeg unavailable')
def test_mlt_renders_relocated_package_with_motion_and_audio(tmp_path, transition):
    movements = CAMERA_MOVEMENT_IDS if transition == 'Cut' else ('zoom_in_pan_right', 'breathe')
    plan = make_plan(tmp_path / 'original', movements, transition=transition)
    path = export_kdenlive(plan, tmp_path / 'export')
    moved = tmp_path / 'moved export'
    path.parent.rename(moved)
    shutil.rmtree(tmp_path / 'original')
    output = tmp_path / 'render.mkv'
    result = subprocess.run(['melt-7', str(moved / path.name), '-consumer',
        f'avformat:{output}', 'vcodec=ffv1', 'acodec=pcm_s16le', 'real_time=-1', 'threads=1'],
        env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'}, cwd=tmp_path,
        capture_output=True, timeout=40)
    assert result.returncode == 0, result.stderr.decode(errors='replace')[-4000:]
    frames = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(output), '-map', '0:v:0',
        '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'], capture_output=True, check=True).stdout
    assert len(frames) == 160 * 90 * 3 * plan.segments[-1].end_frame
    # Both original images have a red background; black output detects broken
    # paths/producers/effects. A spatial gradient reveals actual camera motion.
    stride = 160 * 90 * 3
    start = 12 if transition == 'Cut' else 0
    assert min(frames[start * stride:(start + 1) * stride:3]) > 240
    assert frames[start * stride:(start + 1) * stride] != frames[(start + 11) * stride:(start + 12) * stride]
    if transition == 'Cut':
        # Compare actual MLT pixels with source-image coordinates for every
        # frame of every supported motion, including focal and breathing paths.
        for segment in plan.segments:
            for frame in range(segment.frames):
                x, y, w, h = camera_rectangle(segment, (240, 120), frame)
                for px, py in ((40, 22), (120, 67)):
                    offset = ((segment.start_frame + frame) * 160 * 90 + py * 160 + px) * 3
                    expected = (255, (px + .5 - x) * 240 / w - .5, (py + .5 - y) * 120 / h - .5)
                    assert tuple(frames[offset:offset + 3]) == pytest.approx(expected, abs=5), segment.camera.kind
    audio = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(output), '-map', '0:a:0',
        '-f', 's16le', '-'], capture_output=True, check=True).stdout
    assert len(audio) > 0 and len(set(audio)) > 10
