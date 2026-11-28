"""Visible characters keep their references across analysis and saved scenes."""
from types import SimpleNamespace

import pytest

from prose_to_video.models.scene import Scene, source_hash
from prose_to_video.models.image_job import ImageCapabilities, ProviderResult, ProviderImage
from prose_to_video.pipeline.providers import AISettings
from prose_to_video.pipeline.stills_workflow import (
    Identity, Workflow, Staging, analyze, generate_still, load_workflow,
    reconcile_depicted_characters, regenerate_prompt, scene_catalog)
from test_stills_workflow import FakeAI, session_with_text


def cast():
    return [Identity(identifier='chuck', kind='Character', name='Chuck Midnight',
                     aliases=['Chuck'], description='Clean-shaven host', references=['references/chuck.png']),
            Identity(identifier='sarah', kind='Character', name='Sarah', description='Caller'),
            Identity(identifier='studio', kind='Place', name='Studio', description='Radio studio')]


def scene(**kwargs):
    return Scene(sequence=1, start=0, end=11, text='Chuck waits', **kwargs)


def test_analysis_repairs_missing_links_from_visible_cast(tmp_path):
    class MissingLinks(FakeAI):
        def _request(self, instructions, content, schema):
            result = super()._request(instructions, content, schema)
            if schema is Staging:
                result.depicted_characters = ['Mira']
                result.characters = ['Mira']
                result.identity_links = []
            return result
    session = session_with_text(tmp_path, 'Mira waits.')
    state = Workflow()
    analyze(session, state, MissingLinks(), AISettings())
    assert load_workflow(session).scenes[0].identity_links == ['person']
    assert state.scenes[0].depicted_characters == ['Mira']


@pytest.mark.parametrize('prompt', [
    'Chuck listens at the broadcast desk. Sarah is the remote caller, heard but not physically present or shown on a screen.',
    'Chuck sits at the microphone. No Sarah in the studio.',
    'Chuck sits at the microphone. Sarah is offscreen.',
])
def test_legacy_prompt_recovers_host_without_inserting_voice_only_caller(prompt):
    s = scene(characters=['Chuck Midnight', 'Sarah'], final_prompt=prompt, identity_links=['studio'])
    assert reconcile_depicted_characters(s, cast()) == ['chuck']
    assert s.identity_links == ['studio', 'chuck']


def test_explicit_visible_cast_overrides_source_and_negative_mentions():
    s = scene(characters=['Chuck Midnight', 'Sarah'], depicted_characters=['Chuck'],
              final_prompt='A host with a caller heard remotely. Sarah is mentioned, not shown.')
    assert reconcile_depicted_characters(s, cast()) == ['chuck']
    s.depicted_characters = []
    assert reconcile_depicted_characters(s, cast()) == []
    assert s.identity_links == []


def test_legacy_does_not_infer_people_from_dialogue_or_possessive_location():
    s = scene(characters=['Chuck Midnight'], final_prompt="An empty room in Chuck's studio.")
    assert reconcile_depicted_characters(s, cast()) == []


def test_legacy_alias_does_not_turn_midnight_blue_into_a_person():
    catalog = cast()
    catalog[0].aliases.append('Midnight')
    s = scene(final_prompt='An empty pizza parlor in muted midnight blue.')
    assert reconcile_depicted_characters(s, catalog) == []


def test_legacy_visible_host_can_address_unseen_listeners():
    s = scene(characters=['Chuck Midnight'], final_prompt=
              'Chuck Midnight sits at the microphone as he challenges his unseen listeners.')
    assert reconcile_depicted_characters(s, cast()) == ['chuck']


def test_ambiguous_character_stops_instead_of_guessing():
    catalog = cast() + [Identity(identifier='other', kind='Character', name='Other Chuck',
                                 aliases=['Chuck'], description='')]
    s = scene(depicted_characters=['Chuck'])
    with pytest.raises(ValueError, match='unambiguous.*Chuck'):
        reconcile_depicted_characters(s, catalog)
    assert s.identity_links == []


def test_generation_repairs_saved_scene_and_snapshots_named_reference_bindings(tmp_path, monkeypatch):
    from PySide6.QtGui import QImage
    from prose_to_video.storage import visual_style_preferences
    monkeypatch.setattr(visual_style_preferences, 'load_visual_styles',
                        lambda: SimpleNamespace(selected_prompt=lambda: 'Rough ink illustration'))
    session = session_with_text(tmp_path, 'Chuck waits')
    state = Workflow(prose_hash=source_hash('Chuck waits'), catalogs=cast())
    s = scene(characters=['Chuck Midnight', 'Sarah'], identity_links=['studio'],
              final_prompt='Left panel: Chuck Midnight listens at his radio desk. Right panel: Sarah speaks on her phone.')
    state.scenes = [s]
    state.save(session.root)
    image = QImage(64, 64, QImage.Format_RGB32)
    image.fill(0xff123456)
    ref = session.root / 'references/chuck.png'
    assert image.save(str(ref))
    class Provider:
        name = 'mock'
        def capabilities(self, model):
            return ImageCapabilities(references=True, max_references=1)
        def validate(self, request):
            assert [r.path for r in request.references] == [str(ref)]
            assert 'Reference image 1 defines Chuck Midnight' in request.prompt
            assert 'Preserve this exact character identity' in request.prompt
            assert request.prompt.index('Rough ink illustration') < request.prompt.index('Character continuity:')
        def submit(self, request):
            return ProviderResult(status='Completed', images=[ProviderImage(data=ref.read_bytes(), model='mock')])
    restored = load_workflow(session)
    result = generate_still(session, restored, restored.scenes[0], Provider())
    assert result.identities == ['studio', 'chuck', 'sarah']
    assert result.references == [str(ref)]
    assert load_workflow(session).scenes[0].identity_links == result.identities
    assert 'Reference image 1 defines Chuck Midnight' in result.request['prompt']
    assert 'Character continuity:' not in s.final_prompt


def test_generation_honors_reference_toggle(tmp_path):
    session = session_with_text(tmp_path, 'Chuck waits')
    state = Workflow(catalogs=cast())
    state.image_settings.use_references = False
    s = scene(depicted_characters=['Chuck Midnight'], final_prompt='Chuck waits.')
    state.scenes = [s]
    class Stop(Exception): pass
    class Provider:
        name = 'mock'
        def capabilities(self, model): return ImageCapabilities()
        def validate(self, request):
            assert request.references == []
            assert 'Character continuity:' not in request.prompt
            raise Stop()
    with pytest.raises(Stop):
        generate_still(session, state, s, Provider())
    assert s.identity_links == ['chuck']


def test_version_lookup_uses_part_ownership(tmp_path):
    from prose_to_video.pipeline.manuscript import parse_manuscript
    text = '# Part 1\n\nChuck waits\n\n# Part 2\n\nChuck waits'
    session = session_with_text(tmp_path, text)
    parts = parse_manuscript(text)
    young = cast()[0].model_copy(update={'character_group_id': 'chuck', 'part_ids': [parts[0].identifier]})
    old = young.model_copy(update={'identifier': 'old', 'name': 'Chuck older', 'aliases': ['Chuck'],
                                   'part_ids': [parts[1].identifier], 'references': ['references/older.png']})
    s = Scene(sequence=1, start=parts[1].body_start, end=parts[1].end,
              text=text[parts[1].body_start:parts[1].end], depicted_characters=['Chuck'])
    state = Workflow(catalogs=[young, old])
    assert reconcile_depicted_characters(s, scene_catalog(session, state, s)) == ['old']


def test_regenerate_prompt_can_restore_character_omitted_from_old_links(tmp_path):
    session = session_with_text(tmp_path, 'Mira waits.')
    s = Scene(sequence=1, start=0, end=11, text='Mira waits.', final_prompt='A woman waits.')
    state = Workflow(catalogs=[Identity(identifier='person', kind='Character', name='Mira', description='')], scenes=[s])
    class Regenerate(FakeAI):
        def _request(self, instructions, content, schema):
            result = super()._request(instructions, content, schema)
            assert self.calls[-1][1]['catalog'][0]['name'] == 'Mira'
            result.identity_links = []
            result.depicted_characters = ['Mira']
            return result
    regenerate_prompt(session, state, s, Regenerate())
    assert s.identity_links == ['person']
    assert load_workflow(session).scenes[0].depicted_characters == ['Mira']


def test_visible_cast_editor_round_trips_auto_none_and_names(tmp_path):
    import os
    import subprocess
    import sys
    session = session_with_text(tmp_path, 'Chuck waits')
    state = Workflow(catalogs=cast(), scenes=[scene(final_prompt='Chuck sits.')])
    state.save(session.root)
    script = r"""
import sys
from pathlib import Path
from PySide6.QtWidgets import QApplication
from prose_to_video.gui.stills_window import MainWindow
from prose_to_video.storage.project_files import open_project
from prose_to_video.pipeline.stills_workflow import load_workflow
app = QApplication([])
session = open_project(Path(sys.argv[1]))
window = MainWindow()
window.load(session)
app.processEvents()
window.scene_list.setCurrentRow(0)
field = window.fields['depicted_characters']
assert field.toPlainText() == ''
for text, expected in [('Chuck Midnight', ['Chuck Midnight']), ('[]', []), ('', None)]:
    field.setPlainText(text)
    assert load_workflow(session).scenes[0].depicted_characters == expected
    window.show_scene()
    assert field.toPlainText() == text
window.close()
app.processEvents()
"""
    result = subprocess.run([sys.executable, '-c', script, str(session.root)],
        capture_output=True, text=True, timeout=30, env={**os.environ,
        'QT_QPA_PLATFORM': 'offscreen', 'XDG_CONFIG_HOME': str(tmp_path / 'config')})
    assert result.returncode == 0, result.stderr
