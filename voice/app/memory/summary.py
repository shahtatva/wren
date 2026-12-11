"""The one-sentence session summary the opener picks up from. Prompt: prompts/summary.md.

It reads only what extraction kept: story, feedback and episode memories, and the pipeline items. Never the
transcript, so it can't repeat something extraction left out, and never vibe memories, which the opener must
not use. It runs on GEMINI_SUMMARY_MODEL (a Flash Lite model), or on Flash when that's empty, so extraction
keeps Flash's 20 requests a day. A failed, empty or overlong answer leaves the summary empty, and the opener
then falls through to its other leads. A rate limit is raised, not retried, so the job can pause.
"""

import logging
from pathlib import Path

from pydantic import BaseModel

from app.config import Settings
from app.memory.llm import generate_json, is_rate_limited
from app.memory.types import ExtractedMemory, PipelineItem

logger = logging.getLogger(__name__)

PROMPT_FILE = Path(__file__).resolve().parent / "prompts" / "summary.md"
MAX_SUMMARY_CHARS = 300
SUMMARY_KINDS = ("story", "feedback", "episode")
TRIES = 2  # one retry


class _Summary(BaseModel):
    summary: str


def _pipeline_line(item: PipelineItem) -> str:
    when = " ".join(part for part in (item.next_date, item.next_time) if part)
    parts = [item.company, item.role, item.stage, f"next: {when}" if when else "", item.notes]
    return "- " + " | ".join(part for part in parts if part)


def summary_prompt(memories: list[ExtractedMemory], pipeline: list[PipelineItem]) -> str | None:
    """None when there's no story, feedback or episode memory and no pipeline item: nothing to sum up."""
    kept = [m for m in memories if m.kind in SUMMARY_KINDS]
    if not kept and not pipeline:
        return None
    return PROMPT_FILE.read_text(encoding="utf-8").format(
        memories="\n".join(f"- {m.kind}: {m.text}" for m in kept) or "(none)",
        pipeline="\n".join(_pipeline_line(item) for item in pipeline) or "(none)",
    )


def summarize(memories: list[ExtractedMemory], pipeline: list[PipelineItem], settings: Settings) -> str | None:
    prompt = summary_prompt(memories, pipeline)
    if prompt is None:
        return None
    model = settings.gemini_summary_model or settings.gemini_flash_model
    for attempt in range(1, TRIES + 1):
        try:
            text = " ".join(generate_json(prompt, _Summary, settings, model=model).summary.split())
        except Exception as e:
            if is_rate_limited(e):
                raise  # not a failure: the job pauses and extracts this session later, summary and all
            logger.warning("session summary failed (attempt %d): %s", attempt, type(e).__name__)
            continue
        if text and len(text) <= MAX_SUMMARY_CHARS:
            return text
        logger.warning("session summary unusable (attempt %d): %d characters", attempt, len(text))
    return None
