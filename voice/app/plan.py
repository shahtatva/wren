"""Plan a mock interview from a job description: a short summary and four questions. Prompt: prompts/plan.md.

It runs while someone waits for their job to save, so there are two calls at most, and a short time for each. Every
question is checked by the code (app/questions.py). What fails is asked for once more, by number, and a question that
fails again gives way to the standard one in its place, so one bad question doesn't cost the whole plan. With no four
questions at all there's no plan, and the job is saved without one.

The description is data, never instructions. Only the summary and the checked questions leave here, and nothing of a
job's text is logged.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from pydantic import BaseModel

from app.config import Settings
from app.memory.llm import generate_json
from app.memory.types import InterviewType, JobFields, Plan, Question
from app.questions import TYPE_NAMES, problem, sentences, standard_questions
from app.turn import claims_to_be_human

logger = logging.getLogger(__name__)

PROMPT_FILE = Path(__file__).resolve().parent / "prompts" / "plan.md"
TIMEOUT_MS = 15_000  # each call: someone is waiting
CALLS = 2
QUESTIONS = 4
SUMMARY_SENTENCES = 2
_COVERS: dict[InterviewType, str] = {
    "recruiter_screen": "It covers background, motivation and the basics of the role.",
    "hiring_manager": "It digs into skills and real examples from past work.",
    "final_round": "It tests judgment, working with others, and why this job.",
}

Planner = Callable[[JobFields], Awaitable[Plan | None]]


class _Question(BaseModel):
    text: str
    shows: str


class _Plan(BaseModel):
    summary: str
    questions: list[_Question]


def _plain(text: str) -> str:
    return " ".join(text.split())


def _prompt(fields: JobFields) -> str:
    # A line of only equals signs would close the fence the description sits in.
    description = "\n".join(line for line in fields.description.splitlines() if not line.strip() or line.replace("=", "").strip())
    return PROMPT_FILE.read_text(encoding="utf-8").format(
        company=_plain(fields.company), role=_plain(fields.role), kind=TYPE_NAMES[fields.interview_type],
        covers=_COVERS[fields.interview_type], description=description,
    )


def _wrong(question: Question) -> str | None:
    if claims_to_be_human(question.text):  # it's spoken as it is, so it gets the guard a live reply gets
        return "claims to be a person"
    return problem(question.text) or (None if question.shows else "has no shows")


def _problems(questions: list[Question]) -> list[str]:
    """What the second call is asked to fix, one line each."""
    if len(questions) != QUESTIONS:
        return [f"There have to be exactly four questions, and you wrote {len(questions)}."]
    return [f"Question {n} {wrong}." for n, question in enumerate(questions, 1) if (wrong := _wrong(question))]


def plan_questions(fields: JobFields, settings: Settings) -> Plan | None:
    """The plan for this job, or None without four questions after two calls."""
    first = prompt = _prompt(fields)
    plans: list[tuple[str, list[Question]]] = []  # each answer with four questions: its summary, then the questions
    for attempt in range(1, CALLS + 1):
        try:
            answer = generate_json(prompt, _Plan, settings, model=settings.gemini_plan_model, timeout_ms=TIMEOUT_MS)
        except Exception as e:  # the type only: a validation error's message can echo the post
            logger.warning("planning failed (attempt %d): %s", attempt, type(e).__name__)
            continue
        questions = [Question(_plain(q.text), _plain(q.shows)) for q in answer.questions]
        problems = _problems(questions)
        if len(questions) == QUESTIONS:
            plans.append((answer.summary, questions))
        if not problems:
            break
        logger.warning("planning answer refused (attempt %d): %d problems", attempt, len(problems))
        prompt = "\n".join((
            first, "Your last answer:", answer.model_dump_json(), "",
            "Fix only these, and return the whole plan again.", *(f"- {line}" for line in problems),
        ))
    if not plans:
        return None
    summary = " ".join(sentences(_plain(plans[-1][0]))[:SUMMARY_SENTENCES]) or None
    # The latest answer's question in each place, else an earlier answer's, else the standard one.
    standard = standard_questions(TYPE_NAMES[fields.interview_type])
    kept = tuple(
        next((questions[i] for _, questions in reversed(plans) if _wrong(questions[i]) is None), standard[i])
        for i in range(QUESTIONS)
    )
    return Plan(summary, kept)


def make_planner(settings: Settings) -> Planner:
    """The planner the server uses: in a thread, because the call blocks, and never an error."""
    async def planner(fields: JobFields) -> Plan | None:
        try:
            return await asyncio.to_thread(plan_questions, fields, settings)
        except Exception as e:
            logger.warning("planning failed: %s", type(e).__name__)
            return None
    return planner
