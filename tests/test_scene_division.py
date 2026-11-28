"""Manual pre-analysis boundaries survive editing, analysis and part changes."""
import os
import subprocess
import sys
from pathlib import Path
from threading import Event

import pytest

from prose_to_video.models.scene import Scene, source_hash, validate_partition
from prose_to_video.pipeline.scene_division import paragraph_division, divide_part, split_division, merge_division
from prose_to_video.pipeline.stills_workflow import Workflow, Interval, analyze, load_workflow, Beats, Staging
from prose_to_video.pipeline.providers import AISettings
from prose_to_video.storage.manuscript import ManuscriptStore
from test_stills_workflow import FakeAI, session_with_text


class SentenceBeatsAI(FakeAI):
    def _request(self, instructions, content, schema):
        import json
        if schema is Beats:
            data = json.loads(content)
            self.calls.append((schema, data))
            self.instructions = instructions
            return Beats(beats=[{'first_id': i, 'last_id': i}
                                for i in range(1, len(data['passages']) + 1)])
        return super()._request(instructions, content, schema)


@pytest.mark.parametrize('newline', ['\n', '\r\n', '\r'])
def test_divide_single_line_paragraphs(tmp_path, newline):
    body = newline.join(['Mira waits.', 'She turns.', 'She leaves.']) + newline
    session = session_with_text(tmp_path, body)
    section = ManuscriptStore(session.database).sections(body)[0]
    state = Workflow(scene_detection='paragraph')
    division = divide_part(session, state, section.identifier, None, AISettings())
    assert [body[a:b].strip() for a, b in division.ranges] == ['Mira waits.', 'She turns.', 'She leaves.']
    assert ''.join(body[a:b] for a, b in division.ranges) == body


def test_talk_radio_manuscript_divides_into_prose_lines(tmp_path):
    from prose_to_video.pipeline.manuscript import parse_manuscript
    text = (Path(__file__).parent / 'fixtures' / '001_40_Marvin.md').read_text()
    section = next(s for s in parse_manuscript(text) if 'Talk Radio' in s.heading)
    body = text[section.body_start:section.end]
    session = session_with_text(tmp_path, body)
    section = ManuscriptStore(session.database).sections(body)[0]
    division = divide_part(session, Workflow(scene_detection='paragraph'), section.identifier, None, AISettings())
    assert len(division.ranges) == len([line for line in body.splitlines() if line.strip()])
    assert len(division.ranges) > 20


@pytest.mark.parametrize('mode, expected', [
    ('ai', ['Mira 😀 waits.', 'She turns.', 'She leaves.']),
    ('paragraph', ['Mira 😀 waits. She turns.', 'She leaves.']),
])
def test_divide_uses_settings_and_redetects_existing_layout(tmp_path, mode, expected):
    text = '# First\r\nMira 😀 waits. She turns.\r\n\r\nShe leaves.\r\n\r\n# Other\r\nAnother part stays unchanged.'
    session = session_with_text(tmp_path, text)
    first, other = ManuscriptStore(session.database).sections(text)
    body = text[first.body_start:first.end]
    # Existing saved and analyzed one-scene layouts must not short-circuit detection.
    division = paragraph_division(text[first.body_start:first.end])
    division.ranges = [(0, len(body))]
    completed = Scene(sequence=1, start=first.body_start, end=first.end, text=body,
                      source_version=source_hash(text), final_prompt='Preserve until analysis')
    state = Workflow(scene_detection=mode, density='High', scenes=[completed],
                     scene_divisions={first.identifier: division})
    provider = SentenceBeatsAI()
    result = divide_part(session, state, first.identifier, provider, AISettings())
    assert [body[a:b].strip() for a, b in result.ranges] == expected
    assert ''.join(body[a:b] for a, b in result.ranges) == body
    assert state.scenes == [completed]
    assert not state.catalogs
    assert other.identifier not in state.scene_divisions
    assert load_workflow(session).scene_divisions[first.identifier] == result
    if mode == 'ai':
        assert [schema for schema, _ in provider.calls] == [Beats]
        assert 'Image density: High' in provider.instructions
        assert 'Another part' not in str(provider.calls)
    else:
        assert not provider.calls


def test_analyze_requires_division_and_never_replans_saved_blocks(tmp_path):
    text = 'Mira waits. She turns.\n\nShe leaves.'
    session = session_with_text(tmp_path, text)
    section = ManuscriptStore(session.database).sections(text)[0]
    state = Workflow()
    provider = SentenceBeatsAI()
    with pytest.raises(ValueError, match='Click Divide Scenes'):
        analyze(session, state, provider, AISettings(), require_divisions=True)
    assert not provider.calls
    division = divide_part(session, state, section.identifier, provider, AISettings())
    provider.calls.clear()
    analyze(session, state, provider, AISettings(), require_divisions=True)
    assert [s.text for s in state.scenes] == [text[a:b] for a, b in division.ranges]
    assert not any(schema is Beats for schema, _ in provider.calls)
    validate_partition(text, state.scenes)


@pytest.mark.parametrize('failure', ['invalid', 'canceled', 'changed', 'export_changed', 'provider'])
def test_failed_division_retains_previous_layout(tmp_path, failure):
    text = 'Mira waits. She turns.'
    session = session_with_text(tmp_path, text)
    section = ManuscriptStore(session.database).sections(text)[0]
    state = Workflow(scene_divisions={section.identifier: paragraph_division(text[section.body_start:section.end])})
    state.save(session.root)
    previous = load_workflow(session)
    cancel = Event()
    class FailingAI(SentenceBeatsAI):
        def _request(self, instructions, content, schema):
            result = super()._request(instructions, content, schema)
            if failure == 'invalid':
                result.beats[0].first_id = 2
            elif failure == 'canceled':
                cancel.set()
            elif failure == 'changed':
                session.project.resolved_prose(session.root).write_text('Changed text')
            elif failure == 'export_changed':
                next((session.root / 'output' / 'chapters').glob('*.md')).write_text('Changed export')
            else:
                raise RuntimeError('Provider failed')
            return result
    with pytest.raises((ValueError, RuntimeError)):
        divide_part(session, state, section.identifier, FailingAI(), AISettings(), cancel)
    assert state.scene_divisions == previous.scene_divisions
    assert load_workflow(session) == previous


def test_ai_division_batches_large_parts(tmp_path):
    text = ('Mira waits beside the door. ' * 300) + '\r\n'
    session = session_with_text(tmp_path, text)
    section = ManuscriptStore(session.database).sections(text)[0]
    state = Workflow()
    provider = SentenceBeatsAI()
    result = divide_part(session, state, section.identifier, provider,
                         AISettings(chunk_chars=1000, overlap_chars=100))
    assert len(provider.calls) > 1
    assert all(sum(len(p['text']) for p in content['passages']) <= 1000
               for _, content in provider.calls)
    assert ''.join(text[a:b] for a, b in result.ranges) == text
    assert len(result.ranges) == 300


def test_changing_detection_mode_only_rebuilds_the_divided_part(tmp_path):
    text = '# First\nMira waits.\n\n# Second\nShe turns.\n\nShe leaves.'
    session = session_with_text(tmp_path, text)
    store = ManuscriptStore(session.database)
    first, second = store.sections(text)
    state = Workflow()
    analyze(session, state, FakeAI(), AISettings())
    completed = state.scenes[0]
    completed.final_prompt = 'Keep this edit'
    state.selected[completed.identifier] = 'saved-image'
    state.timeline = [Interval(scene_id=completed.identifier, start=0, end=3, speech_start=0, speech_end=3)]
    store.decide(text, first.identifier, first.classification, False, False)
    state.scene_detection = 'paragraph'
    divide_part(session, state, second.identifier, None, AISettings())
    analyze(session, state, FakeAI(), AISettings(), require_divisions=True)
    assert len(state.scenes) == 3
    assert state.scenes[0].identifier == completed.identifier
    assert state.scenes[0].final_prompt == 'Keep this edit'
    assert state.selected[completed.identifier] == 'saved-image'
    assert state.timeline[0].scene_id == completed.identifier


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
    division = paragraph_division(text[second.body_start:second.end])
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
    division = paragraph_division(text[section.body_start:section.end])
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
    state = Workflow(scene_divisions={section.identifier: paragraph_division(text[section.body_start:section.end])})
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
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton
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
window.state.scene_detection = 'paragraph'
window.show()
window.workspace_tabs.setCurrentWidget(window.start)
window.divide_scenes_button.click()
app.processEvents()
editor = window.division_editor
assert window.source_stack.currentWidget() is editor
assert not window.state.scenes  # Paragraph division requires no story analysis.
assert len(editor.blocks) == 3
assert editor.blocks[0].isReadOnly()
assert [button.text() for button in editor.findChildren(QPushButton)] == ['Merge Selected', 'Split at Cursor']
assert all(block.verticalScrollBar().maximum() == 0 for block in editor.blocks)
first_id = window.division_part().identifier
assert not window.pre_analysis_notes.isEnabled()
editor.click_block(0, Qt.NoModifier)
assert window.pre_analysis_notes.isEnabled() and window.pre_analysis_notes.toPlainText() == ''
window.pre_analysis_notes.setPlainText('Location: 70s radio studio\nStill type: Split')
editor.click_block(1, Qt.NoModifier)
assert window.pre_analysis_notes.toPlainText() == ''
window.pre_analysis_notes.setPlainText('Lighting: blue')
editor.click_block(0, Qt.NoModifier)
assert window.pre_analysis_notes.toPlainText().startswith('Location: 70s radio studio')
assert load_workflow(session).scene_divisions[first_id].notes_for(1) == 'Lighting: blue'
window.pre_analysis_notes.clear()
editor.click_block(1, Qt.NoModifier)
window.pre_analysis_notes.clear()
editor.click_block(1, Qt.ControlModifier)
editor.click_block(0, Qt.ControlModifier)
assert not editor.selected and not window.pre_analysis_notes.isEnabled()

# Plain clicks select both blocks; only adjacent pairs can merge.
QTest.mouseClick(editor.blocks[0].viewport(), Qt.LeftButton)
QTest.mouseClick(editor.blocks[2].viewport(), Qt.LeftButton)
assert editor.selected == {0, 2} and not editor.merge_button.isEnabled()
QTest.mouseClick(editor.blocks[2].viewport(), Qt.LeftButton, Qt.ControlModifier)
QTest.mouseClick(editor.blocks[1].viewport(), Qt.LeftButton)
assert editor.selected == {0, 1} and editor.merge_button.isEnabled()
# Clicking selected prose focuses one block for cursor splitting.
QTest.mouseClick(editor.blocks[0].viewport(), Qt.LeftButton)
assert editor.selected == {0}
QTest.mouseClick(editor.blocks[1].viewport(), Qt.LeftButton)
QTest.mouseClick(editor.blocks[2].viewport(), Qt.LeftButton)
assert editor.selected == {0, 1, 2} and editor.merge_button.isEnabled()
original_prose = ''.join(block._source_text for block in editor.blocks)
editor.merge_button.click()
app.processEvents()
assert len(editor.blocks) == 1
assert editor.blocks[0]._source_text == original_prose
window.undo()
app.processEvents()
assert len(editor.blocks) == 3
QTest.mouseClick(editor.blocks[0].viewport(), Qt.LeftButton)
QTest.mouseClick(editor.blocks[1].viewport(), Qt.LeftButton)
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


def test_gui_ai_division_finishes_with_editable_blocks_and_undo(tmp_path):
    script = r'''
import sys
from pathlib import Path
from time import monotonic
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
import prose_to_video.gui.stills_window as gui
from prose_to_video.pipeline.providers import AISettings
from prose_to_video.pipeline.stills_workflow import Beats, load_workflow
from test_scene_division import SentenceBeatsAI
from test_stills_workflow import session_with_text

app = QApplication([])
window = gui.MainWindow()
session = session_with_text(Path(sys.argv[1]), 'Mira waits. She turns.\n\nShe leaves.')
window.load(session)
window.show()
window.workspace_tabs.setCurrentWidget(window.start)
provider = SentenceBeatsAI()
gui.make_provider = lambda settings: provider
gui.load_ai_settings = lambda: AISettings()
window.divide_scenes_button.click()
assert window.worker is not None
assert not window.divide_scenes_button.isEnabled()
assert not window.selected_story_parts.isEnabled()
deadline = monotonic() + 5
while window.worker is not None and monotonic() < deadline:
    QTest.qWait(10)
assert window.worker is None, window.status.text()
assert window.source_stack.currentWidget() is window.division_editor
assert len(window.division_editor.blocks) == 3
assert window.division_editor.isEnabled()
assert not window.state.catalogs and not window.state.scenes
assert [schema for schema, _ in provider.calls] == [Beats]
assert len(load_workflow(session).scene_divisions) == 1
window.undo()
assert not window.state.scene_divisions
assert not load_workflow(session).scene_divisions
assert window.source_stack.currentWidget() is window.source_view
errors = []
gui.QMessageBox.warning = lambda *args: errors.append(str(args[-1]))
window.analyze()
assert window.worker is None
assert len(errors) == 1 and 'Click Divide Scenes' in errors[0]
assert [schema for schema, _ in provider.calls] == [Beats]
window.close()
'''
    result = subprocess.run([sys.executable, '-c', script, str(tmp_path)],
                            capture_output=True, text=True, timeout=30,
                            env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen',
                                 'PYTHONPATH': os.pathsep.join([str(Path(__file__).parent), 'src']),
                                 'XDG_CONFIG_HOME': str(tmp_path / 'config')})
    assert result.returncode == 0, result.stderr
