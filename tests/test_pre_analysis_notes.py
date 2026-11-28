"""Scene-local guidance reaches analysis, place discovery, and prompt regeneration."""
import json

import pytest

from prose_to_video.pipeline.providers import AISettings
from prose_to_video.pipeline.scene_division import paragraph_division, split_division, merge_division
from prose_to_video.pipeline.stills_workflow import (
    Workflow, Identity, CatalogResult, Staging, analyze, load_workflow, regenerate_prompt, dependency)
from prose_to_video.storage.manuscript import ManuscriptStore
from test_stills_workflow import FakeAI, session_with_text


class NotesAI(FakeAI):
    def _request(self, instructions, content, schema):
        data = json.loads(content)
        if schema is CatalogResult and 'pre_analysis_notes' in data:
            self.calls.append((schema, data))
            assert 'places explicitly introduced' in instructions
            return CatalogResult(identities=[Identity(kind='Place', name='70s radio studio',
                description='Analog consoles, wood panels')])
        result = super()._request(instructions, content, schema)
        if schema is Staging and data.get('pre_analysis_notes'):
            assert "user's explicit direction" in instructions
            result.location = '70s radio studio'
            result.composition = 'Split composition'
            result.final_prompt = data['pre_analysis_notes']
            result.identity_links += [c['identifier'] for c in data['catalog'] if c['kind'] == 'Place']
        return result


def prepared(tmp_path):
    text = 'Mira waits.\n\nShe turns.'
    session = session_with_text(tmp_path, text)
    part = ManuscriptStore(session.database).sections(text)[0]
    division = paragraph_division(text)
    return session, part, Workflow(scene_divisions={part.identifier: division})


def test_notes_are_local_persisted_and_reanalyze_only_changed_scene(tmp_path):
    session, part, state = prepared(tmp_path)
    division = state.scene_divisions[part.identifier]
    key = division.note_key(*division.ranges[0])
    division.pre_analysis_notes[key] = 'Location: 70s radio studio\nStill type: Split'
    state.save(session.root)
    state = load_workflow(session)
    ai = NotesAI()
    analyze(session, state, ai, AISettings(), require_divisions=True)
    first, second = state.scenes
    requests = [data for schema, data in ai.calls if schema is Staging]
    assert requests[0]['pre_analysis_notes'] == first.pre_analysis_notes
    assert requests[1]['pre_analysis_notes'] == second.pre_analysis_notes == ''
    assert first.composition == 'Split composition'
    assert first.location == '70s radio studio'
    place = next(c for c in state.catalogs if c.kind == 'Place')
    assert place.part_ids == [part.identifier] and place.identifier in first.identity_links
    assert load_workflow(session).scenes[0] == first
    original_second = second.model_dump()
    state.selected[first.identifier] = 'saved-still'
    ai.calls.clear()
    analyze(session, state, ai, AISettings())
    assert not ai.calls

    state.scene_divisions[part.identifier].pre_analysis_notes[key] += '\nLighting: blue'
    analyze(session, state, ai, AISettings())
    assert [data['prose'] for schema, data in ai.calls if schema is Staging] == ['Mira waits.']
    assert state.scenes[0].identifier == first.identifier
    assert state.selected[first.identifier] == 'saved-still'
    assert state.scenes[1].model_dump() == original_second
    first = state.scenes[0]
    assert first.prompt_dependency == dependency(state, first)
    ai.calls.clear()
    regenerate_prompt(session, state, first, ai)
    assert ai.calls[-1][1]['pre_analysis_notes'].endswith('Lighting: blue')

    state.scene_divisions[part.identifier].pre_analysis_notes.clear()
    ai.calls.clear()
    analyze(session, state, ai, AISettings())
    assert len([s for s, _ in ai.calls if s is Staging]) == 1
    assert state.scenes[0].pre_analysis_notes == ''
    assert state.scenes[1].model_dump() == original_second


def test_failed_reanalysis_retains_scene_and_resumes_with_notes(tmp_path):
    session, part, state = prepared(tmp_path)
    analyze(session, state, FakeAI(), AISettings())
    original = state.scenes[0].model_dump()
    division = state.scene_divisions[part.identifier]
    division.pre_analysis_notes[division.note_key(*division.ranges[0])] = 'Location: 70s radio studio'

    class FailingAI(NotesAI):
        def _request(self, instructions, content, schema):
            if schema is Staging:
                raise RuntimeError('offline')
            return super()._request(instructions, content, schema)

    with pytest.raises(RuntimeError, match='offline'):
        analyze(session, state, FailingAI(), AISettings())
    assert state.scenes[0].model_dump() == original
    state = load_workflow(session)
    analyze(session, state, NotesAI(), AISettings())
    assert state.scenes[0].pre_analysis_notes == 'Location: 70s radio studio'


def test_split_and_merge_keep_notes_attached_to_their_prose():
    body = 'First sentence. Second sentence.\n\nOther scene.'
    division = paragraph_division(body)
    division.pre_analysis_notes = {division.note_key(*division.ranges[0]): 'First note',
                                   division.note_key(*division.ranges[1]): 'Other note'}
    split = split_division(division, body, 0, body.index('Second'))
    assert [split.notes_for(i) for i in range(3)] == ['First note', '', 'Other note']
    merged = merge_division(split, body, [1, 2])
    assert [merged.notes_for(i) for i in range(2)] == ['First note', 'Other note']
    merged = merge_division(merged, body, [0, 1])
    assert merged.notes_for(0) == 'First note\n\nOther note'
