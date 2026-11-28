"""Saved, part-local scene boundaries chosen before story analysis."""
from pydantic import BaseModel, ConfigDict

from prose_to_video.models.scene import source_hash


class SceneDivision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    body_hash: str
    ranges: list[tuple[int, int]]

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


def initial_division(text, section, scenes):
    from prose_to_video.pipeline.stills_workflow import paragraph_spans
    body = text[section.body_start:section.end]
    digest = source_hash(text)
    existing = [(s.start - section.body_start, s.end - section.body_start) for s in scenes
                if section.body_start <= s.start < s.end <= section.end
                and s.source_version == digest and s.final_prompt]
    division = SceneDivision(body_hash=source_hash(body), ranges=existing)
    try:
        division.validate_body(body)
    except ValueError:
        division.ranges = paragraph_spans(body)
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
    return division.model_copy(update={'ranges': ranges})


def merge_division(division, body, indices):
    division.validate_body(body)
    indices = sorted(indices)
    if len(indices) != 2 or indices[1] != indices[0] + 1:
        raise ValueError('Select exactly two adjacent scene blocks to merge.')
    first, last = indices
    ranges = list(division.ranges)
    ranges[first:last+1] = [(ranges[first][0], ranges[last][1])]
    return division.model_copy(update={'ranges': ranges})
