"""Saved, part-local scene boundaries chosen before story analysis."""
from dataclasses import replace
import json
from threading import Event

from pydantic import BaseModel, ConfigDict, Field

from prose_to_video.models.scene import source_hash


def plan_beats(text, block, density, request, key, description, discard_invalid=lambda result: None):
    """Choose validated visual beats from bounded passages, shared by both entry points."""
    from prose_to_video.pipeline.stills_workflow import Beats
    result = request(key, 'Divide passages into meaningful visual beats, one still per beat. '
        'Choose action, setting, viewpoint, reveal or composition changes, not one per sentence. '
        'For mixed action and technical explanation, use a separate explanatory beat when one '
        'image cannot clearly communicate both. Keep continuous action together otherwise. '
        'Cover every supplied ID once, in order, with contiguous inclusive first_id/last_id. '
        f'Image density: {density}. Low favors fewer images; High favors more.',
        {'passages': [{'id': i, 'text': text[a:b]} for i, (a, b) in enumerate(block, 1)]},
        Beats, description)
    position = 1
    ranges = []
    for beat in result.beats:
        if beat.first_id != position or beat.last_id < position or beat.last_id > len(block):
            discard_invalid(result)
            raise ValueError('AI returned a gap or overlap; retry scene division')
        ranges.append((block[position-1][0], block[beat.last_id-1][1]))
        position = beat.last_id + 1
    if position != len(block) + 1:
        discard_invalid(result)
        raise ValueError('AI did not cover every passage; retry scene division')
    return ranges


def divide_part(session, state, part_id, provider, settings, cancel=None, progress=lambda *_: None):
    """Detect boundaries for one part; publish only a complete, validated layout."""
    from prose_to_video.pipeline.chapter_sources import analysis_source
    from prose_to_video.pipeline.stills_workflow import units
    from prose_to_video.storage.manuscript import ManuscriptStore
    from prose_to_video.utils.prose import read_prose

    cancel = cancel or Event()
    text = read_prose(session.project.resolved_prose(session.root))
    section = next((s for s in ManuscriptStore(session.database).sections(text)
                    if s.identifier == part_id), None)
    if section is None:
        raise ValueError('This part has changed. Select the part again before dividing scenes.')
    body = text[section.body_start:section.end]
    if not body.strip():
        raise ValueError('This part has no prose to divide into scenes.')
    selected_section = replace(section, included=True)
    analysis_text = analysis_source(session, [selected_section], text)
    prose = analysis_text[section.body_start:section.end]

    def check():
        if cancel.is_set():
            raise ValueError('Scene division canceled; previous scene boundaries retained.')
        if read_prose(session.project.resolved_prose(session.root)) != text:
            raise ValueError('Prose changed during scene division; retry Divide Scenes.')
        if analysis_source(session, [selected_section], text) != analysis_text:
            raise ValueError('Chapter export changed during scene division; retry Divide Scenes.')

    check()
    if state.scene_detection == 'paragraph':
        progress('Dividing scenes · One scene per paragraph')
        ranges = paragraph_division(body).ranges
    else:
        spans = [(a, b) for a, b in units(body, max(200, settings.chunk_chars // 2))
                 if body[a:b].strip()]
        batches, batch, size = [], [], 0
        for a, b in spans:
            if batch and size + b - a > settings.chunk_chars:
                batches.append(batch)
                batch, size = [], 0
            batch.append((a, b))
            size += b - a
        if batch:
            batches.append(batch)

        def request(key, instructions, content, schema, description):
            check()
            progress(description + f' · Waiting for {settings.model} to respond')
            result = schema.model_validate(provider._request(instructions, json.dumps(content), schema))
            check()
            return result

        detected = []
        for number, block in enumerate(batches, 1):
            description = (f'Dividing scenes · Reading story passages {number}/{len(batches)} '
                           f'({state.density.lower()} image density)')
            detected.extend(plan_beats(prose, block, state.density, request,
                                       f'divide-{part_id}-{number}', description))
        # Keep blank lines and separators attached to a neighboring scene so the
        # editable blocks cover the original body exactly, including CRLFs.
        cuts = [0, *(a for a, _ in detected[1:]), len(body)]
        ranges = list(zip(cuts, cuts[1:]))
    division = SceneDivision(body_hash=source_hash(body), ranges=ranges)
    division.validate_body(body)
    check()
    previous = state.scene_divisions.get(part_id)
    if previous and previous.body_hash == division.body_hash:
        division.pre_analysis_notes = {key: value for key, value in previous.pre_analysis_notes.items()
                                       if key in {division.note_key(a, b) for a, b in ranges}}
    state.scene_divisions[part_id] = division
    try:
        state.save(session.root)
    except OSError:
        if previous is None:
            state.scene_divisions.pop(part_id, None)
        else:
            state.scene_divisions[part_id] = previous
        raise
    progress(f'Scene division ready · {len(ranges)} scene blocks saved. Review them, then Analyze Story.')
    return division


class SceneDivision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    body_hash: str
    ranges: list[tuple[int, int]]
    pre_analysis_notes: dict[str, str] = Field(default_factory=dict)

    @staticmethod
    def note_key(start, end):
        return f'{start}:{end}'

    def notes_for(self, index):
        return self.pre_analysis_notes.get(self.note_key(*self.ranges[index]), '')

    def validate_body(self, body):
        if self.body_hash != source_hash(body):
            raise ValueError('This part has changed. Click Divide Scenes to review new boundaries.')
        position = 0
        for start, end in self.ranges:
            if start != position or not start < end <= len(body) or not body[start:end].strip():
                raise ValueError('Scene blocks must cover the part in order without empty scenes.')
            position = end
        if position != len(body):
            raise ValueError('Scene blocks must cover all the text in this part.')

    def absolute_ranges(self, text, section):
        self.validate_body(text[section.body_start:section.end])
        return [(section.body_start + a, section.body_start + b) for a, b in self.ranges]


def paragraph_division(body):
    from prose_to_video.pipeline.stills_workflow import paragraph_spans
    ranges = paragraph_spans(body)
    # Manuscripts also use one source line per paragraph, without blank lines.
    # Prefer explicit blank-line paragraphs when present so wrapped paragraphs
    # keep their lines together. Otherwise honor the manuscript's line breaks.
    if len(ranges) == 1:
        starts = []
        offset = 0
        for line in body.splitlines(keepends=True):
            if line.strip():
                starts.append(offset)
            offset += len(line)
        if len(starts) > 1:
            cuts = [0, *starts[1:], len(body)]
            ranges = list(zip(cuts, cuts[1:]))
    division = SceneDivision(body_hash=source_hash(body), ranges=ranges)
    division.validate_body(body)
    return division


def split_division(division, body, index, offset):
    division.validate_body(body)
    start, end = division.ranges[index]
    cut = start + offset
    if not start < cut < end or not body[start:cut].strip() or not body[cut:end].strip():
        raise ValueError('Place the cursor inside the scene with story text on both sides.')
    if body[cut-1:cut+1] == '\r\n':
        raise ValueError('Place the cursor before or after the line break.')
    ranges = list(division.ranges)
    ranges[index:index+1] = [(start, cut), (cut, end)]
    notes = dict(division.pre_analysis_notes)
    original = notes.pop(division.note_key(start, end), '')
    # Keep guidance on the first block; a new block starts without guidance.
    if original:
        notes[division.note_key(start, cut)] = original
    return division.model_copy(update={'ranges': ranges, 'pre_analysis_notes': notes})


def merge_division(division, body, indices):
    division.validate_body(body)
    indices = sorted(indices)
    if (len(indices) < 2 or indices != list(range(indices[0], indices[-1] + 1))
            or indices[0] < 0 or indices[-1] >= len(division.ranges)):
        raise ValueError('Select two or more consecutive scene blocks to merge.')
    first, last = indices[0], indices[-1]
    ranges = list(division.ranges)
    notes = dict(division.pre_analysis_notes)
    merged_notes = '\n\n'.join(filter(None, (notes.pop(division.note_key(*ranges[i]), '') for i in indices)))
    ranges[first:last+1] = [(ranges[first][0], ranges[last][1])]
    if merged_notes:
        notes[division.note_key(*ranges[first])] = merged_notes
    return division.model_copy(update={'ranges': ranges, 'pre_analysis_notes': notes})
