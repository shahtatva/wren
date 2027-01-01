"""Interview questions: the standard sets, and the checks every planned question has to pass.

No I/O and no model calls. A planned question is spoken word for word (app/mock.py), so it has to ask one thing and be
sayable. problem() says why one can't be asked. The planner (app/plan.py) checks what the model wrote with it, and the
standard questions below, which stand in for a question or a whole plan that failed, pass it too.
"""

import re

from app.memory.types import InterviewType, Question
from app.voice.segment import Segmenter

MAX_WORDS = 34  # a question this long can still be followed by ear

# What each type is called wherever it's read or spoken. Each name reads back as its type (interview_type).
TYPE_NAMES: dict[InterviewType, str] = {
    "recruiter_screen": "recruiter screen",
    "hiring_manager": "hiring manager interview",
    "final_round": "final round",
}

_STANDARD: dict[InterviewType, tuple[Question, ...]] = {
    "recruiter_screen": (
        Question("Walk me through your background.", "Where they are now, what led here, and what they want next."),
        Question(
            "What draws you to this kind of role?",
            "One specific reason tied to the work itself, and something from their past that backs it up.",
        ),
        Question(
            "Tell me about a piece of work you're proud of.",
            "One real piece of work, what they did themselves, and how it turned out.",
        ),
        Question(
            "What matters most to you in your next job?", "One or two honest priorities, and why they fit this role."
        ),
    ),
    "hiring_manager": (
        Question(
            "Walk me through the work you've done that's closest to this role.",
            "One or two real jobs or projects, what they did in them, and how that carries over.",
        ),
        Question(
            "Tell me about a hard problem you solved at work.",
            "The problem in a sentence, what they did themselves, and how it ended.",
        ),
        Question(
            "Tell me about a time you disagreed with someone you worked with.",
            "What each side wanted, what they did about it, and how it ended.",
        ),
        Question(
            "How would you spend your first month here?",
            "What they'd learn first, who they'd talk to, and one early result they'd aim for.",
        ),
    ),
    "final_round": (
        Question(
            "Why is this the right next step for you?",
            "A reason that's about this role, not only about leaving the last one, and how it fits where they're going.",
        ),
        Question(
            "Tell me about the result you're proudest of.",
            "One real result, their own part in it, and a number or a change people could see.",
        ),
        Question(
            "Tell me about a time something you led went wrong.",
            "What went wrong, their own part in it, and what they changed after.",
        ),
        Question(
            "What would a past coworker say you still need to work on?",
            "One real weakness, and what they're doing about it.",
        ),
    ),
}

_FINAL = re.compile(r"\b(?:final|on[\s-]?site|panel|loop)", re.IGNORECASE)

# A sentence that asks something: it ends on a question mark, closing quotes or brackets allowed, or it asks someone to
# tell, at its start or after a comma: "Okay, tell me more about that.", "To start, walk me through your background."
# The verb needs its "me" or "us", since a reaction can hold the same verbs: "So you'd greet them, walk through the demo,
# and then close.", "Talk time was the part you tracked." A few can only be asking when they open the sentence.
_ENDS_ON_QUESTION = re.compile(r"\?[\"'\u201d\u2019)\]]*$")
_LEADS = r"(?:(?:okay|ok|so|now|and|please|then)\W+)*"
_ASK_VERB = re.compile(
    rf"(?:^\W*|,\s*){_LEADS}(?:tell|walk|talk|take|give|show|help)\s+(?:me|us)\b"
    rf"|^\W*{_LEADS}(?:(?:describe|explain|elaborate|expand\s+on|go\s+deeper|talk\s+(?:through|about)|walk\s+through)\b"
    r"|say\s+(?:(?:a\s+(?:bit|little)|some)\s+)?more\b|share\s+(?:an?|one|some|the|your|with|what|how|more)\b)",
    re.IGNORECASE,
)

# Two asks in one sentence: "Tell me about a deal and how it ended.", "Why this role, and why now?". Not "how you'd
# plan and run a pilot", which is one.
_JOINED = re.compile(
    r"\b(?:and|or|but|then|plus)\s+(?:(?:then|also|so)\s+)?"
    r"(?:(?:how|what|why|when|where|who|which)\b(?!\s+(?:to|not)\b)"
    r"|(?:tell|walk|describe|explain|give|share|talk)\s+(?:me|us|through|about)\b"
    r"|(?:did|do|does|would|could|can|have|has|were|was|is|are)\s+(?:you|it|that|they|there|this)\b)",
    re.IGNORECASE,
)
_UNSAYABLE = re.compile(r"[\[\](){}<>/\\|*_#\r\n]|https?:|\bwww\.", re.IGNORECASE)


def interview_type(stage: str | None) -> InterviewType:
    """Which type a pipeline row's free-text stage is. Anything else, or none, is a recruiter screen."""
    if "manager" in (stage or "").lower():
        return "hiring_manager"
    return "final_round" if _FINAL.search(stage or "") else "recruiter_screen"


def standard_questions(stage: str | None) -> tuple[Question, ...]:
    """The four to ask when none were planned. A general interview, with no stage, asks the recruiter screen's."""
    return _STANDARD[interview_type(stage)]


def sentences(text: str) -> list[str]:
    """The text's sentences, cut where the spoken reply is cut (voice/segment.py), however long each one is."""
    segmenter = Segmenter(max_words=10_000)
    return [*segmenter.feed(text), *segmenter.flush()]


def asks(sentence: str) -> bool:
    """Whether a sentence asks something (_ENDS_ON_QUESTION, _ASK_VERB)."""
    sentence = sentence.strip()
    return _ENDS_ON_QUESTION.search(sentence) is not None or _ASK_VERB.search(sentence) is not None


def problem(text: str) -> str | None:
    """Why this can't be asked out loud as one question, worded to follow "Question 2", or None when it can."""
    if _UNSAYABLE.search(text):
        return "can't be said aloud"
    if len(text.split()) > MAX_WORDS:
        return "is too long"
    asked = sum(map(asks, sentences(text)))
    if asked == 0:
        return "asks nothing"
    if asked > 1:
        return "asks more than one thing"
    return "joins two asks" if _JOINED.search(text) else None
