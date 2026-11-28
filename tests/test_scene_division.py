"""Manual pre-analysis boundaries survive editing, analysis and part changes."""
import os
import subprocess
import sys
from pathlib import Path
from threading import Event

import pytest

from prose_to_video.models.scene import validate_partition
from prose_to_video.pipeline.scene_division import initial_division, split_division, merge_division
from prose_to_video.pipeline.stills_workflow import Workflow, Interval, analyze, load_workflow, Beats, Staging
from prose_to_video.pipeline.providers import AISettings
from prose_to_video.storage.manuscript import ManuscriptStore
from test_stills_workflow import FakeAI, session_with_text


@pytest.mark.parametrize('mode', ['ai', 'paragraph'])
def test_manual_boundaries_preserve_completed_parts_and_resume(tmp_path, mode):
    text = '# First\nMira waits.\n\n# Second\nMira 😀 turns. She stops.\r\n\r\nShe leaves.\r\n'
    session = session_with_text(tmp_path, text)
    store = ManuscriptStore(session.database)
    first, second = store.sections(text)
    store.decide(text, second.identifier, second.classification, False, False)
    state = Workflow(scene_detection=mode)
    analyze(session, state, FakeAI(), AISettings())
    completed = state.scenes[0]
    completed.final_prompt = 'Keep my prompt'
    state.selected[completed.identifier] = 'saved-image'
    state.timeline = [Interval(scene_id=completed.identifier, start=0, end=3, speech_start=0, speech_end=3)]
    store.decide(text, first.identifier, first.classification, False, False)
    store.decide(text, second.identifier, second.classification, True, False)
    body = text[second.body_start:second.end]
    division = initial_division(text, second, state.scenes)
    division = merge_division(division, body, [0, 1])
    division = split_division(division, body, 0, body.index('She stops.'))
    state.scene_divisions[second.identifier] = division
    state.save(session.root)
    restored = load_workflow(session)
    provider = FakeAI()
    cancel = Event()
    def progress(message):
        if message.startswith('Writing scene 3/'):
            cancel.set()
    with pytest.raises(ValueError, match='Canceled'):
        analyze(session, restored, provider, AISettings(), cancel, progress)
    resumed = load_workflow(session)
    analyze(session, resumed, provider, AISettings())
    validate_partition(text, resumed.scenes)
    assert [(s.start, s.end) for s in resumed.scenes[1:]] == division.absolute_ranges(text, second)
    assert resumed.scenes[0].identifier == completed.identifier
    assert resumed.scenes[0].final_prompt == 'Keep my prompt'
    assert resumed.selected[completed.identifier] == 'saved-image'
    assert resumed.timeline == state.timeline
    assert not any(schema is Beats for schema, _ in provider.calls)
    assert [c['prose'] for schema, c in provider.calls if schema is Staging] == [
        'Mira 😀 turns.', 'She stops.\r\n\r\nShe leaves.']
    # Revising this part replaces only the affected scenes and their placements.
    scene_ids = [s.identifier for s in resumed.scenes]
    resumed.scene_divisions[second.identifier] = merge_division(division, body, [0, 1])
    analyze(session, resumed, provider, AISettings())
    assert len(resumed.scenes) == 2
    assert resumed.scenes[0].identifier == completed.identifier
    assert resumed.scenes[1].identifier not in scene_ids
    assert resumed.timeline == state.timeline
    assert resumed.selected[completed.identifier] == 'saved-image'
    calls = len(provider.calls)
    analyze(session, resumed, provider, AISettings())
    assert len(provider.calls) == calls


def test_stale_division_stops_before_ai(tmp_path):
    text = 'Mira waits.\n\nShe leaves.'
    session = session_with_text(tmp_path, text)
    section = ManuscriptStore(session.database).sections(text)[0]
    division = initial_division(text, section, [])
    division.body_hash = 'old source'
    state = Workflow(scene_divisions={section.identifier: division})
    provider = FakeAI()
    with pytest.raises(ValueError, match='part has changed'):
        analyze(session, state, provider, AISettings())
    assert not provider.calls


def test_manual_and_automatic_parts_can_be_analyzed_together(tmp_path):
    text = '# First\nMira waits.\n\nShe turns.\n\n# Second\nShe leaves. She returns.'
    session = session_with_text(tmp_path, text)
    section = ManuscriptStore(session.database).sections(text)[0]
    state = Workflow(scene_divisions={section.identifier: initial_division(text, section, [])})
    provider = FakeAI()
    analyze(session, state, provider, AISettings())
    validate_partition(text, state.scenes)
    assert [s.text.strip() for s in state.scenes] == [
        'Mira waits.', 'She turns.', 'She leaves. She returns.']
    beat_requests = [c for schema, c in provider.calls if schema is Beats]
    assert len(beat_requests) == 1
    assert 'Mira waits.' not in str(beat_requests)


def test_scene_blocks_mouse_cursor_persistence_and_undo(tmp_path):
    script = r'''
import sys
from pathlib import Path
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox
from prose_to_video.gui.main_window import MainWindow
from prose_to_video.models.scene import Scene, source_hash
from prose_to_video.pipeline.stills_workflow import load_workflow
from test_stills_workflow import session_with_text

app = QApplication([])
errors = []
QMessageBox.warning = lambda *args: errors.append(str(args[-1]))
text = '# First\nMira 😀 waits.\r\nShe turns.\r\n\r\nShe stops.\r\n\r\nShe leaves.\n\n# Second\nMira returns.'
session = session_with_text(Path(sys.argv[1]), text)
window = MainWindow()
window.load(session)
window.show()
window.workspace_tabs.setCurrentWidget(window.start)
window.divide_scenes_button.click()
app.processEvents()
editor = window.division_editor
assert window.source_stack.currentWidget() is editor
assert not window.state.scenes  # No AI work required to divide.
assert len(editor.blocks) == 3
assert editor.blocks[0].isReadOnly()
first_id = window.division_part().identifier

# Plain clicks select both blocks; only adjacent pairs can merge.
QTest.mouseClick(editor.blocks[0].viewport(), Qt.LeftButton)
QTest.mouseClick(editor.blocks[2].viewport(), Qt.LeftButton)
assert editor.selected == {0, 2} and not editor.merge_button.isEnabled()
editor.headings[2].click()
QTest.mouseClick(editor.blocks[1].viewport(), Qt.LeftButton)
assert editor.selected == {0, 1} and editor.merge_button.isEnabled()
editor.merge_button.click()
app.processEvents()
assert len(editor.blocks) == 2

# Place an actual mouse caret after emoji and CRLF, without selecting text.
block = editor.blocks[0]
cursor = block.textCursor()
cursor.setPosition(len('Mira 😀 waits.\n'.encode('utf-16-le')) // 2)
block.setTextCursor(cursor)
QTest.mouseClick(block.viewport(), Qt.LeftButton, pos=block.cursorRect().center())
assert not block.textCursor().hasSelection()
assert block.source_cursor_offset() == len('Mira 😀 waits.\r\n')
assert editor.split_button.isEnabled()
editor.split_button.click()
app.processEvents()
assert len(editor.blocks) == 3
division = load_workflow(session).scene_divisions[first_id]
assert division.ranges[0][1] == len('Mira 😀 waits.\r\n')

# Part navigation preserves independent layouts; Undo persists the prior split.
window.undo()
app.processEvents()
assert len(editor.blocks) == 2
window.selected_story_parts.setCurrentRow(1)
window.divide_scenes_button.click()
app.processEvents()
second_id = window.division_part().identifier
assert len(editor.blocks) == 1
assert len(window.state.scene_divisions) == 2
window.selected_story_parts.setCurrentRow(0)
app.processEvents()
assert len(editor.blocks) == 2
window.close()
window = MainWindow()
window.load(session)
app.processEvents()
assert len(window.division_editor.blocks) == 2
assert set(window.state.scene_divisions) == {first_id, second_id}
# Subsequent structural edits in Scenes keep the saved Analyze layout in sync.
section = window.division_part()
division = window.state.scene_divisions[first_id]
window.state.scenes = [Scene(sequence=i+1, start=a, end=b, text=text[a:b],
                            source_version=source_hash(text), final_prompt='Saved prompt')
                       for i, (a, b) in enumerate(division.absolute_ranges(text, section))]
window.refresh()
window.scene_list.setCurrentRow(0)
cut = text.index('She turns.')
window.prose.selected_source_range = lambda: (cut, cut + 1)
window.split_scene()
assert len(window.state.scene_divisions[first_id].ranges) == 3
assert load_workflow(session).scene_divisions[first_id].ranges[0][1] == cut - section.body_start
assert not errors, errors
window.close()
'''
    result = subprocess.run([sys.executable, '-c', script, str(tmp_path)],
                            capture_output=True, text=True, timeout=30,
                            env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen',
                                 'PYTHONPATH': os.pathsep.join([str(Path(__file__).parent), 'src']),
                                 'XDG_CONFIG_HOME': str(tmp_path / 'config')})
    assert result.returncode == 0, result.stderr
