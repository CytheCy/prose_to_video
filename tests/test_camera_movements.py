"""Scene movement persistence and actual rendered frame coverage."""
import shutil
import subprocess

import pytest
from PySide6.QtGui import QImage

from prose_to_video.models.camera_movement import CAMERA_MOVEMENT_IDS
from prose_to_video.models.scene import Scene
from prose_to_video.models.video_render import PlannedSegment, RenderSettings
from prose_to_video.pipeline.still_camera import still_camera
from prose_to_video.pipeline.stills_workflow import Workflow, dependency
from prose_to_video.rendering.ffmpeg_renderer import image_filter


def test_static_hold_limit_ignores_exclusions_and_preserves_other_movements(tmp_path):
    from prose_to_video.pipeline.still_camera import limit_static_holds

    labels = ['static_hold'] * 9 + ['pan_left'] + ['static_hold'] * 3
    scenes = [Scene(sequence=i + 1, start=i, end=i + 1, text='A', camera_movement=label)
              for i, label in enumerate(labels)]
    scenes[1].production_included = False
    state = Workflow(scenes=scenes)
    expected = ['static_hold', 'static_hold', 'static_hold', 'slow_drift',
                'static_hold', 'static_hold', 'slow_drift', 'static_hold',
                'static_hold', 'pan_left', 'static_hold', 'static_hold', 'slow_drift']
    assert [s.camera_movement for s in state.scenes] == expected
    limit_static_holds(state.scenes)
    assert [s.camera_movement for s in state.scenes] == expected

    # Saving a manual edit must repair a newly introduced run too.
    state.scenes[3].camera_movement = 'static_hold'
    state.save(tmp_path)
    restored = Workflow.model_validate_json((tmp_path / 'stills-workflow.json').read_text())
    assert [s.camera_movement for s in restored.scenes] == expected


def test_old_static_chapter_exports_motion_every_third_still(tmp_path):
    import wave
    import xml.etree.ElementTree as ET
    from types import SimpleNamespace
    from prose_to_video.models.scene import source_hash
    from prose_to_video.pipeline.audio_transcription import source_file_hash
    from prose_to_video.pipeline.stills_workflow import Interval, Still, render_plan
    from prose_to_video.storage.kdenlive_export import export_kdenlive

    text = 'ABCDEFGHI'
    prose = tmp_path / 'story.txt'
    prose.write_text(text)
    audio = tmp_path / 'narration.wav'
    with wave.open(str(audio), 'wb') as stream:
        stream.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        stream.writeframes(b'\0\0' * 8000 * 9)
    image_path = tmp_path / 'still.png'
    image = QImage(160, 90, QImage.Format_RGB32)
    image.fill(0xff123456)
    assert image.save(str(image_path))
    state = Workflow(prose_hash=source_hash(text), timeline_audio_hash=source_file_hash(audio),
                     render_settings=RenderSettings(width=160, height=90, frame_rate=12))
    for i, char in enumerate(text):
        scene = Scene(sequence=i + 1, start=i, end=i + 1, text=char)
        state.scenes.append(scene)
        still = Still(scene_id=scene.identifier, source_hash=state.prose_hash, start=i,
                      end=i + 1, excerpt=char, path='still.png', prompt='Still')
        state.stills.append(still)
        state.selected[scene.identifier] = still.identifier
        state.timeline.append(Interval(scene_id=scene.identifier, start=i, end=i + 1,
                                       speech_start=i, speech_end=i + 1))
    # Simulate the old saved chapter, before the new pacing rule existed.
    raw = state.model_dump_json()
    state = Workflow.model_validate_json(raw)
    expected = ['Static', 'Static', 'slow_drift'] * 3
    assert [still_camera(s.camera_movement, state.render_settings, seed=s.identifier).kind
            for s in state.scenes] == expected
    session = SimpleNamespace(root=tmp_path, project=SimpleNamespace(
        identifier='test', resolved_audio=lambda root: audio, resolved_prose=lambda root: prose))
    # Also cover callers that mutate scenes without saving/reloading first.
    state.scenes[2].camera_movement = 'static_hold'
    plan = render_plan(session, state)
    assert [s.camera.kind for s in plan.segments] == expected
    path = export_kdenlive(plan, tmp_path / 'export')
    rects = ET.parse(path).findall("playlist[@id='video_track_a']/entry/filter/property[@name='rect']")
    animated = [len({key.split('=', 1)[1] for key in rect.text.split(';')}) > 1 for rect in rects]
    assert animated == [False, False, True] * 3


def test_movement_does_not_stale_still_prompt():
    scene = Scene(sequence=1, start=0, end=1, text='A')
    state = Workflow(scenes=[scene])
    original = dependency(state, scene)
    scene.camera_movement = 'zoom_in_focal_point'
    scene.camera_focal_x = .1
    scene.camera_focal_y = .9
    assert dependency(state, scene) == original
    restored = Workflow.model_validate_json(state.model_dump_json()).scenes[0]
    assert (restored.camera_movement, restored.camera_focal_x, restored.camera_focal_y) == ('zoom_in_focal_point', .1, .9)
    with pytest.raises(ValueError):
        Scene.model_validate(scene.model_dump() | {'camera_focal_x': 1.1})
    with pytest.raises(ValueError):
        Scene.model_validate(scene.model_dump() | {'camera_movement': 'invalid'})


@pytest.mark.parametrize('label', CAMERA_MOVEMENT_IDS)
def test_camera_path_stays_bounded(label):
    camera = still_camera(label, RenderSettings(motion_intensity='Strong'), .1, .9, 'scene')
    assert 1 <= camera.start_zoom < 2
    assert 1 <= camera.end_zoom < 2
    for name in ('start_x', 'end_x', 'start_y', 'end_y'):
        assert 0 <= getattr(camera, name) <= 1
    if 'pan_left' in label or label == 'pan_left':
        assert camera.end_x < camera.start_x
    if 'pan_right' in label or label == 'pan_right':
        assert camera.end_x > camera.start_x
    if label == 'zoom_out':
        assert camera.start_zoom > camera.end_zoom
    if label == 'zoom_in_focal_point':
        assert camera.start_x == camera.end_x == .1
        assert camera.start_y == camera.end_y == .9
    assert still_camera('slow_drift', RenderSettings(), seed='scene') == still_camera('slow_drift', RenderSettings(), seed='scene')


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='FFmpeg unavailable')
@pytest.mark.parametrize('size', [(90, 160), (250, 70)])
def test_rendered_moving_images_never_expose_gaps(tmp_path, size):
    image = QImage(*size, QImage.Format_RGB32); image.fill(0xffff0000)
    path = tmp_path / 'red.png'; assert image.save(str(path))
    settings = RenderSettings(width=160, height=90, frame_rate=6, motion_intensity='Strong')
    for label in CAMERA_MOVEMENT_IDS:
        if label == 'static_hold':
            continue  # Static holds retain the user's letterbox setting.
        segment = PlannedSegment(scene_id='s', shot_id='s', source_start=0, source_end=1,
            start_frame=0, end_frame=6, width=160, height=90, frame_rate=6, fit_policy='fit',
            camera=still_camera(label, settings, 0, 1, 'scene'))
        result = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-vf', image_filter(segment, 'black'),
            '-frames:v', '6', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'], capture_output=True, timeout=20)
        assert result.returncode == 0, (label, result.stderr.decode())
        assert len(result.stdout) == 160 * 90 * 3 * 6
        # Inspect every pixel of every frame, including corners and end frames.
        assert min(result.stdout[0::3]) > 240, label
        assert max(result.stdout[1::3]) < 10, label
        assert max(result.stdout[2::3]) < 10, label


def test_movement_editor_persists_and_undoes(tmp_path):
    import os
    import sys
    script = r'''
import sys
from pathlib import Path
from PySide6.QtWidgets import QApplication
from prose_to_video.gui.main_window import MainWindow
from prose_to_video.models.scene import Scene
from prose_to_video.pipeline.stills_workflow import load_workflow
from prose_to_video.storage.project_files import create_project
app = QApplication([])
window = MainWindow()
session = create_project(Path(sys.argv[1]), 'camera')
window.load(session)
window.state.scenes = [Scene(sequence=1, start=0, end=1, text='A')]
window.state.save(session.root)
window.refresh()
window.scene_list.setCurrentRow(0)
scene = window.state.scenes[0]
fields = list(window.fields)
assert fields.index('camera_movement') == fields.index('camera_position') + 1
box = window.camera_movement_boxes[scene.identifier]
box.setCurrentText('pan_up_left')
assert load_workflow(session).scenes[0].camera_movement == 'pan_up_left'
assert window.fields['camera_movement'].toPlainText() == 'pan_up_left'
window.undo()
assert load_workflow(session).scenes[0].camera_movement == 'static_hold'
assert window.camera_movement_boxes[scene.identifier].currentText() == 'static_hold'
window.fields['camera_movement'].setPlainText('zoom_in_focal_point')
window.update_scene_camera(scene.identifier, 'camera_focal_x', .2)
assert load_workflow(session).scenes[0].camera_focal_x == .2

# A manual edit that creates three holds updates both the saved state and controls.
window.state.scenes = [Scene(sequence=i+1, start=i, end=i+1, text='A',
    camera_movement='zoom_in' if i == 1 else 'static_hold') for i in range(3)]
window.state.save(session.root)
window.refresh()
middle, last = window.state.scenes[1:]
window.camera_movement_boxes[middle.identifier].setCurrentText('static_hold')
assert [s.camera_movement for s in load_workflow(session).scenes] == [
    'static_hold', 'static_hold', 'slow_drift']
assert window.camera_movement_boxes[last.identifier].currentText() == 'slow_drift'
window.undo()
assert [s.camera_movement for s in load_workflow(session).scenes] == [
    'static_hold', 'zoom_in', 'static_hold']
assert window.camera_movement_boxes[last.identifier].currentText() == 'static_hold'
assert window.close()
'''
    result = subprocess.run([sys.executable, '-c', script, str(tmp_path)], capture_output=True,
        text=True, timeout=30, env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen',
                                 'XDG_CONFIG_HOME': str(tmp_path / 'config')})
    assert result.returncode == 0, result.stderr
