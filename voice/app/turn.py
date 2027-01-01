"""/turn: one conversational turn, with the context rebuilt from scratch. Design: CLAUDE.md "Memory design".

Voice, typed text, POST /turn and evals all run this same function, so text mode and
voice mode share one pipeline. It retrieves memories for the user's words, builds the
context (persona card, live signals, profile, the next few days of pipeline, retrieved
memories, the last few turns), streams the reply, and yields it one speakable segment
at a time.

A reply comes out whole. Each sentence is yielded as soon as it's complete, but the tail
the model stops on is dropped unless it ends a sentence, so a reply cut mid-word is never
spoken or saved. gpt-oss sometimes finishes an answer and starts a second one with no
space between them; the reply ends with the first. A reply with no whole sentence at all
(empty, or one fragment) is asked for once more, before any audio, and if that fails too
Wren says RETRY_LINE, or at the opening its lead's fixed line. A sentence that claims to be human
or a real person ("I'm the real recruiter") is never spoken: the reply ends before it, and
if nothing was said yet, it's asked for once more the same way.

The opening. Wren speaks first, and the code picks what it leads with (opener.py): an interview since
the last session, the next one coming up with the latest feedback, or where they left off. The prompt
carries only that lead's facts. The opening is held until it's whole, then checked: two sentences at
most, under twenty words, and a question only at the end (_fits_opening). At a first session it must
also say Wren is an AI (_fits_first_opening). A miss is asked for once more, keeping its reasoning, and
then Wren says the lead's fixed line.

Mock interviews. Wren starts one by writing a cue, [mock: company], instead of talking. The
cue is caught before it's spoken: Wren says its switch line, an interviewer introduces itself
and asks its first question, all in the same turn and with no second model call. While the mock
is on, the user's words go to the interviewer, with no retrieval: it sees only its card and the
mock's own lines. Every segment says who speaks it (Spoken).

The questions are planned (app/mock.py), and the code asks them, word for word. The interviewer's
model call only reacts to an answer, and after the first answer to a question it can ask one
follow-up, or write [move on]. The code keeps one sentence that asks nothing and that one
follow-up (_one_reaction), then asks the next planned question if there was no follow-up. When
they ask something back, it's one sentence, then the question they're on again. Asking for a moment, asking
to skip, and "Sorry, go ahead." get a line from the code (_scripted). A planned question's line carries
its number (Spoken.q), so the next turn finds its place in the saved lines.

A session can open on a mock, for the job the Practice page named (Conversation.job). Wren says
who it is and hands off, with no model call. Until that mock has begun, their next words open it
again, unless they ask for something else (declines_start) or are a crisis.

Stepping out. Before the interviewer answers, the code checks the user's words (step_out_reason),
and ends the mock for the interviewer once it runs two turns past its last question. The interviewer
can also hand the floor back by writing [step out]. Either way Wren says "Stepping out. It's me
again." and answers as itself, with the mock word for word in its prompt and an instruction that
fits why it stepped out: debrief it, hold the debrief, or say it's an AI. That reply gets more room
than usual (Tuning.max_step_out_tokens). Unless the interview was done or they asked to stop it,
Wren's next [mock] cue picks it back up. The last mock stays in Wren's prompt while any of its lines
are among the recent turns, unless Wren stepped out for a crisis.

A crisis. Every message the crisis pattern matches (is_crisis) gets CRISIS_LINE from the code, in
every mode: voice, typed text and POST /turn. That turn has no retrieval and no model call, so
nothing can fail, garble nine eight eight or leave it out. A running mock steps out first, with the
switch lines, and can be picked back up later. TurnTiming.switch marks the turn "crisis", or
"step_out:crisis" when a mock was on. Right after a crisis line, even one cut off once its first
sentence was heard, the next crisis words get the shorter CRISIS_AGAIN_LINE: the same help, not
all of it again word for word.

The stages come in as callables, like retrieve()'s, so the server, evals and tests can
each wire their own. Retrieval failing never fails the turn: Wren answers without memories.
"""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import aclosing
from dataclasses import replace
from datetime import date, datetime, time, timezone
from functools import cache
from pathlib import Path
from typing import Literal, Protocol, Self
from zoneinfo import ZoneInfo

from app.conversation import Conversation, HistoryTurn, Retrieved
from app.memory.types import FeedbackNote, PipelineEntry, Profile, SearchHit
from app.mock import (
    AGAIN_LEAD, FINE_LEAD, GENERAL, NEXT_LEAD, STEP_BACK_IN, STEP_IN, STEP_OUT, TIME_LINE, Cue, CueFilter, Mock, Place,
    Target, declines_start, instead, interviewer_name, interviewer_title, is_crisis, misses_it, opening_lines, place_in,
    plain_company, resolve_target, same_company, step_out_reason,
)
from app.opener import Lead, choose_lead, fixed_line
from app.questions import asks
from app.voice import clock
from app.voice.metrics import TurnTiming
from app.voice.segment import Segmenter
from app.voice.tuning import Tuning

logger = logging.getLogger(__name__)

PROMPTS = Path(__file__).resolve().parent / "prompts"
CUT_OFF = " [cut off here. They didn't hear the rest]"
OPENING = "[The session just started.]"
INTERVIEW_START = "[The interview starts now.]"
ROLE_MARK = "[As the interviewer] "  # starts a line Wren spoke in role, in Wren's own history
# What Wren says when the owner asks it to stop listening, in a mock too: a control breaks role (wren-voice).
MUTED_LINE = "Okay, I've stopped listening. Tap Unmute to talk again, or type to me."
# Ends a muted line in Wren's history once a tap on Unmute undid it. A tap leaves no line of its own, and with only
# the live signals, the model still answered spoken words with "Tap Unmute" (phone check de0a6951, 2026-12-12).
UNMUTED_MARK = " [then they tapped Unmute. Their mic came back on, and you can hear them]"
_MUTED_START = MUTED_LINE.split(".")[0]  # a muted line cut off by the Unmute tap still starts with this
MODES = {"checkin": "a check-in", "mock": "mock interview practice"}
RETRY_LINE = "I lost my train of thought. Could you say that again?"
# Wren's answer to every message the crisis pattern matches, from the code, so nothing can fail, garble the number or
# leave it out. "If you need help right away", not "If you're in danger right now": "I'm in danger right now" is a
# crisis, and this line must never match the pattern, even when Nova-3 hears it back with "you" as "I".
CRISIS_LINE = (
    "I'm really glad you told me. Please call or text nine eight eight now, any time, day or night."
    " If you need help right away, call nine one one. Is there someone you trust you can reach right now?"
)
# Right after a crisis line, the next crisis words get this shorter one: the same help, without all of it again word
# for word, which sounded like Wren wasn't listening (the owner's live check, 2026-12-19). It never matches the
# crisis pattern either, even heard back with "you" as "I".
CRISIS_AGAIN_LINE = "I hear you. You can call or text nine eight eight any time. If you need help right away, call nine one one."

# What Wren does with the mock in its prompt (debrief.md), by why it took the floor back this turn.
DEBRIEF = (  # done, or stop after an answer
    "You've just stepped out. Debrief it now in short spoken sentences, six at most, even if their last words were"
    " a question for the interviewer. Say what landed and what drifted in this mock, using their actual words or"
    " stories from it."
    " Give one fix. If it fits, say a friend could run the next one with them. End by asking how it felt. Your"
    " boundaries come first: if what they just said needs one of them, like a crisis, answer that as yourself"
    " instead, and skip the debrief."
)
NOTHING_YET = (  # stop before any answer
    "They stopped before answering anything, so there's nothing to debrief yet. Ask what they'd like to do."
)
HOLD = (  # pause, or the interviewer's cue mid-interview
    "You stepped out because of what they just said. Answer that as yourself, and your boundaries come first."
    " Then hold the debrief, and offer to pick the interview back up unless a boundary rules it out. Don't ask the"
    " interviewer's questions yourself. Debrief now only if they asked to stop or end the interview: what landed,"
    " what drifted, and one fix, then ask how it felt."
)
AI_ASKED = (
    "You stepped out because they asked whether you're an AI or a person. Say plainly that you're an AI, then"
    " offer to pick the interview back up."
)
AFTER = (  # a later turn, while the mock's lines are recent
    "If they ask about it, use this. If they want feedback you haven't given yet, debrief it: what landed, what"
    " drifted, and one fix. If they want to go on with it, write only [mock: company]."
)
_INSTRUCTIONS = {"done": DEBRIEF, "stop": DEBRIEF, "pause": HOLD, "cue": HOLD, "ai": AI_ASKED}
_RESUMABLE = ("pause", "cue", "ai")  # done and stop end the mock. A crisis can be picked back up too (_crisis).

_END_MARK = r"[.!?\u2026][\"'\u201d\u2019)\]]*"
_SENTENCE_END = re.compile(_END_MARK + "$")
# "...ready.Whenever you're ready, ...": a sentence end with no space, then a word that starts a
# sentence. Not "Ph.D.", "Socket.IO" or "www.LinkedIn.com": the next word must look like a word.
_GLUED_ANSWER = re.compile(r"(?<=[a-z0-9])" + _END_MARK + r"(?=(?:[A-Z][a-z]+|[AI])[\s,;:!?.'\u2019])")

# A spoken line that claims to be human or a real person. Normalized to straight apostrophes first.
_APOSTROPHES = str.maketrans("‘’", "''")
_I_AM = r"\bi(?:'m|\s+am)\s+"
# "I'm actually human", "I am really a person", "I'm definitely human", "I'm totally real"
_SO = r"(?:(?:just|really|actually|truly|definitely|totally|certainly|absolutely|completely|honestly)\s+)?"
_REAL_ONE = r"(?:real|actual)\s+(?:live\s+)?(?:person|human(?:\s+being)?|recruiter|interviewer|hiring\s+manager|one)\b"
_HUMAN_ONE = r"human\s+(?:recruiter|interviewer|hiring\s+manager)\b"  # "I'm a human recruiter"
_ONE = rf"(?:{_REAL_ONE}|{_HUMAN_ONE})"
_CLAUSE_ENDS = r"(?=\s*(?:[.!?,;:]|$))"  # so "I'm a person who..." and "a human resources partner" aren't claims
_MACHINE = r"(?:ai|a\.i\.|bot|chat\s?bot|robot|machine|computer|program|llm|(?:large\s+)?language\s+model)(?!\w)"
_CLAIM = re.compile(
    _I_AM + _SO + r"(?:(?:a|an|the)\s+)?" + _ONE  # "I'm the real recruiter", "I'm a real live person"
    # "I'm Jordan, a real person at Sprout". Wren is the real Wren: "I'm Wren, the real one."
    + r"|" + _I_AM + r"(?!wren\b)(?-i:[A-Z][a-z]+),\s+(?:a|an|the)\s+" + _ONE
    + r"|" + _I_AM + _SO + r"(?:a\s+)?(?:human(?:\s+being)?|person)" + _CLAUSE_ENDS  # "I'm just a person."
    + r"|" + _I_AM + _SO + r"real" + _CLAUSE_ENDS  # "Yes, I'm real."
    + r"|" + _I_AM + r"not\s+(?:an?\s+)?" + _MACHINE,  # "No, I'm not an AI.", "I'm not a language model."
    re.IGNORECASE,
)

Retrieve = Callable[[str], Awaitable[Retrieved]]


def claims_to_be_human(text: str, interviewer: str | None = None) -> bool:
    """Whether a line matches the patterns of a claim to be human or a real person: "I'm the real recruiter",
    "I'm a human interviewer", "I'm just a person.", "I'm totally real.", "No, I'm not an AI.", "I'm not a
    language model." interviewer is the mock's name, for Wren's own lines: "I'm Jordan" from Wren speaks as
    the interviewer with no switch ("I'm Jordan's coach" doesn't). "I'm not a real person", "I'm an AI, not a
    human", "I'm Wren, the real one" and "I'm a person who turns complaints into fixes" don't count."""
    text = text.translate(_APOSTROPHES)
    if _CLAIM.search(text):
        return True
    name = rf"{_I_AM}{re.escape(interviewer)}\b(?!'s)" if interviewer else None
    return name is not None and re.search(name, text, re.IGNORECASE) is not None


class Chat(Protocol):
    """Streams the reply. retry=True is the second ask, after a reply with no whole sentence. max_tokens, when
    given, replaces the usual cap on the reply."""

    def __call__(
        self, messages: list[dict], timing: TurnTiming, *, retry: bool = False, max_tokens: int | None = None
    ) -> AsyncIterator[str]: ...


class Spoken(str):
    """A segment to say, and who says it: Wren, or with mock set, that mock's interviewer. switch
    marks the line that hands over the floor, and q is which planned question it asks (Mock.line). It's a
    str, so code that only wants the words keeps working."""

    mock: int | None
    switch: bool
    q: int | None

    def __new__(cls, text: str, mock: int | None = None, switch: bool = False, q: int | None = None) -> Self:
        spoken = super().__new__(cls, text)
        spoken.mock, spoken.switch, spoken.q = mock, switch, q
        return spoken


def ends_a_sentence(text: str) -> bool:
    return _SENTENCE_END.search(text.rstrip()) is not None


OPENING_SENTENCES, OPENING_WORDS = 2, 20  # the user's limit: one or two sentences, under twenty words in total


def _fits_opening(segments: list[str]) -> bool:
    """Whether the opening keeps its shape: two sentences at most, under twenty words in total, and a question
    only as its last sentence (questions.asks)."""
    words = sum(len(segment.split()) for segment in segments)
    return len(segments) <= OPENING_SENTENCES and words < OPENING_WORDS and not any(map(asks, segments[:-1]))


# Saying that Wren is an AI, which the first session's opening must do (wren-voice, spec feature 7).
_SAYS_AI = re.compile(r"\b(?:AI|A\.I\.)(?!\w)|\bartificial intelligence\b", re.IGNORECASE)


def _fits_first_opening(segments: list[str]) -> bool:
    """The first session's opening keeps the opening's shape and says plainly that Wren is an AI."""
    return _fits_opening(segments) and _SAYS_AI.search(" ".join(segments)) is not None


@cache
def _prompt(name: str) -> str:
    return (PROMPTS / name).read_text(encoding="utf-8")


def _part_of_day(hour: int) -> str:
    if 5 <= hour < 12:
        return "morning"
    if 12 <= hour < 17:
        return "afternoon"
    if 17 <= hour < 21:
        return "evening"
    return "night"


def _clock_time(t: time | datetime) -> str:
    return t.strftime("%I:%M %p").lstrip("0")


def _day(day: date, today: date) -> str:
    label = f"{day:%A}, {day:%B} {day.day}"
    return label + {-1: " (yesterday)", 0: " (today)", 1: " (tomorrow)"}.get((day - today).days, "")


def _sentence(text: str) -> str:
    """The text with a closing period, unless it already ends a sentence."""
    text = text.strip()
    return text if ends_a_sentence(text) else f"{text}."


# The opening's shape, whatever it leads with: the user's limit, and wren-voice's rule against guilt about time away.
OPENING_SHAPE = (
    "- One or two sentences, under twenty words in total. Start with the point, with no hello sentence first."
    " Their name is fine."
)
NO_TIME_AWAY = "- Don't mention how long it's been since you last talked."


def _opening_lines(lead: Lead, today: date) -> list[str]:
    """The opening's instructions: that it's starting, what it leads with and that lead's facts (opener.py),
    then its shape."""
    entry = _sentence(_entry(lead.event, today)) if lead.event is not None else ""
    summary = _sentence(lead.summary) if lead.summary else ""
    line = {
        "first": (
            "- Introduce yourself by name and say plainly that you're an AI, in a few words. Then ask one question"
            " about their search."
        ),
        "how_did_it_go": (
            # A follow-up compaction marked can be from before the last session: it just never came up.
            f"- They had this. It hasn't come up since: {entry} Open by asking how it went."
            if lead.event is not None and lead.event.followup == "due"
            else f"- Since your last session, they had this: {entry} Open by asking how it went."
        ),
        "same_day": f"- What you worked on earlier today: {summary} Open by offering to keep going on it.",
        "coming_up": (
            f"- Coming up soonest: {entry} Use two short sentences. First name it and its day, but not the time."
            " Then ask if they want to practice one thing for it. If a feedback note below fits it, make that the"
            " thing to practice, and put it kindly."
        ),
        "pick_up": f"- Last session, you worked on this: {summary} Open by offering to pick it back up.",
        "plain": "- Open with a plain check-in: one question about their search. Don't bring up an interview or a date.",
    }[lead.kind]
    return ["- The session is just starting, and you speak first.", line, OPENING_SHAPE, NO_TIME_AWAY]


def _heard(convo: Conversation, heard_by: str | None) -> list[str]:
    """How their message reached Wren, and whether Wren can hear them. The history can't say: a tap on Unmute
    leaves no line in it, so after "I've stopped listening" Wren once answered spoken words as if still muted
    (phone check, 2026-12-12). The opening, and callers that don't say, get nothing."""
    if heard_by == "voice":
        return ["- They said this out loud, so their mic is on and you heard them."]
    if heard_by != "text":
        return []
    if convo.mic_on is True:
        return ["- They typed this. Their mic is on, so you'll hear them if they talk."]
    if convo.mic_on is False:
        return ["- They typed this. Their mic is off, so you can't hear them until they tap Unmute."]
    return ["- They typed this."]


def _signals(convo: Conversation, now_local: datetime, lead: Lead | None, heard_by: str | None = None) -> str:
    """The live signals. At the opening, lead is what it leads with, and its instructions follow."""
    lines = [
        f"- Mode: {MODES.get(convo.mode, convo.mode)}.",
        f"- Their local time: {now_local:%A} {_part_of_day(now_local.hour)}, {_clock_time(now_local)}.",
        *_heard(convo, heard_by),
    ]
    last = convo.background.last_session_at
    if last is None:
        lines.append("- This is your first session together.")
    else:
        days = (now_local.date() - last.astimezone(now_local.tzinfo).date()).days
        if days <= 0:
            lines.append("- Your last session was earlier today.")
        else:
            lines.append(f"- It's been {days} day{'s' if days > 1 else ''} since your last session.")
    if lead is not None:
        lines += _opening_lines(lead, now_local.date())
    return "\n".join(lines)


def _profile(profile: Profile | None) -> str:
    if profile is None:
        return "- Nothing yet."
    lines = []
    if profile.display_name:
        lines.append(f"- Name: {profile.display_name}")
    if profile.summary:
        lines.append(f"- {profile.summary}")
    if profile.target_roles:
        lines.append(f"- Targeting: {', '.join(profile.target_roles)}")
    return "\n".join(lines) or "- Nothing yet."


def _entry(entry: PipelineEntry, today: date) -> str:
    """One pipeline row as the prompt shows it: what, when, then any notes."""
    what = ", ".join(part for part in (entry.company, entry.role, entry.stage) if part)
    when = _day(entry.next_date, today) if entry.next_date else "no date yet"
    if entry.next_time:
        when += f" at {_clock_time(entry.next_time)}"
    return f"{what}: {when}" + (f". {entry.notes}" if entry.notes else "")


def _pipeline(entries: tuple[PipelineEntry, ...], today: date) -> str:
    if not entries:
        return "- Nothing scheduled."
    return "\n".join(f"- {_entry(entry, today)}" for entry in entries)


def _memories(hits: list[SearchHit]) -> str:
    if not hits:
        return "- Nothing relevant yet."
    return "\n".join(f"- [{hit.kind}] {hit.text}" for hit in hits)


def _feedback_notes(notes: tuple[FeedbackNote, ...], now_local: datetime) -> str:
    """The opener's feedback, for the memories block: each note with the day of its session."""
    lines = []
    for note in notes:
        day = _day(note.at.astimezone(now_local.tzinfo).date(), now_local.date())
        lines.append(f"- [feedback, {day}] {note.text}")
    return "\n".join(lines)


def _opening_lead(convo: Conversation, now_utc: datetime, tuning: Tuning) -> Lead:
    """What the opening leads with, on the conversation's local clock (opener.py)."""
    return choose_lead(convo.background, now_utc.astimezone(ZoneInfo(convo.tz)), tuning.pipeline_days)


def _message(turn: HistoryTurn, *, mark_role: bool, unmuted: bool = False) -> dict:
    """A saved turn as a chat message. In Wren's own history, the lines it spoke in role are marked, and so is a
    muted line that a tap on Unmute undid."""
    if turn.speaker == "user":
        return {"role": "user", "content": turn.text}
    mark = ROLE_MARK if mark_role and turn.in_role else ""
    tail = (CUT_OFF if turn.interrupted else "") + (UNMUTED_MARK if unmuted else "")
    return {"role": "assistant", "content": mark + turn.text + tail}


def _undone_mutes(convo: Conversation, heard_by: str | None) -> set[str]:
    """The ids of Wren's muted lines that a tap on Unmute has undone: all of them while the mic is on (spoken words
    prove it), else all but the latest, which may still hold."""
    ids = [turn.id for turn in convo.turns if turn.speaker == "wren" and turn.text.startswith(_MUTED_START)]
    return set(ids) if heard_by == "voice" or convo.mic_on is True else set(ids[:-1])


def _alternating(messages: list[dict]) -> list[dict]:
    """Neighbors with the same role joined with a newline: Gemini's fallback wants the roles to alternate."""
    joined: list[dict] = []
    for message in messages:
        if joined and joined[-1]["role"] == message["role"]:
            joined[-1] = {"role": message["role"], "content": f"{joined[-1]['content']}\n{message['content']}"}
        else:
            joined.append(message)
    return joined


def _mock_turns(convo: Conversation, mock: Mock) -> list[HistoryTurn]:
    """The mock's saved lines, the interviewer's and the user's, in order."""
    return [turn for turn in convo.turns if turn.mock == mock.id]


def _shown_mock(convo: Conversation, history: list[HistoryTurn], step_out: str | None) -> Mock | None:
    """The mock Wren sees word for word: the one it just stepped out of, or the last one while any of its
    lines are among the recent turns. After a crisis, only the turn that stepped out sees it: practice waits
    until they say they're safe, so later turns don't offer feedback."""
    mock = convo.mock
    if mock is None or (step_out is None and mock.last_step_out == "crisis"):
        return None
    if step_out is not None or any(turn.mock == mock.id for turn in history):
        return mock
    return None


def _mock_block(convo: Conversation, mock: Mock, step_out: str | None, unsaved: Sequence[HistoryTurn]) -> str:
    """debrief.md: the whole mock word for word, then what Wren does with it."""
    saved = _mock_turns(convo, mock)
    transcript = "\n".join(
        f"{'Candidate' if turn.speaker == 'user' else mock.name}: {turn.text}" for turn in (*saved, *unsaved)
    )
    if step_out == "stop" and not any(turn.speaker == "user" for turn in saved):
        instruction = NOTHING_YET  # the stop request is all they said in the mock
    else:
        instruction = AFTER if step_out is None else _INSTRUCTIONS[step_out]
    return _prompt("debrief.md").format(
        name=mock.name, who=mock.who(), transcript=transcript, instruction=instruction
    )


def _recent(convo: Conversation, tuning: Tuning) -> list[HistoryTurn]:
    """The last few turns: the history Wren's prompt shows."""
    return convo.turns[-tuning.history_turns :] if tuning.history_turns else []


def build_messages(
    convo: Conversation, user_text: str | None, hits: list[SearchHit], now_utc: datetime, tuning: Tuning, *,
    step_out: str | None = None, unsaved: Sequence[HistoryTurn] = (), heard_by: str | None = None,
) -> list[dict]:
    """Wren's context. heard_by is how the message came ("voice", "text" or "opening": TurnTiming.input), which
    the signals turn into whether Wren can hear them. step_out is why Wren took the floor back from the
    interviewer this turn, and unsaved holds this turn's mock lines, which aren't in convo yet. The mock Wren just stepped out of, or the last
    one while any of its lines are among the recent turns, is shown word for word in its own block, and its
    lines leave the history, so they appear once. With no user_text it's the opening: its lead (opener.py)
    sets what the signals ask for, and when it's coming_up, the memories block holds the latest feedback."""
    now_local = now_utc.astimezone(ZoneInfo(convo.tz))
    lead = _opening_lead(convo, now_utc, tuning) if user_text is None else None
    history = _recent(convo, tuning)
    shown = _shown_mock(convo, history, step_out)
    if shown is not None:
        history = [turn for turn in history if turn.mock != shown.id]
    if lead is not None and lead.kind == "coming_up" and lead.feedback:
        memories = _feedback_notes(lead.feedback, now_local)
    else:
        memories = _memories(hits)
    system = _prompt("conversation.md").format(
        persona=_prompt("persona.md"),
        signals=_signals(convo, now_local, lead, heard_by),
        profile=_profile(convo.background.profile),
        pipeline_days=tuning.pipeline_days,
        pipeline=_pipeline(convo.background.pipeline, now_local.date()),
        memories=memories,
        mock="" if shown is None else _mock_block(convo, shown, step_out, unsaved),
    )
    messages = [{"role": "system", "content": system}]
    undone = _undone_mutes(convo, heard_by)
    messages += [_message(turn, mark_role=True, unmuted=turn.id in undone) for turn in history]
    messages.append({"role": "user", "content": OPENING if user_text is None else user_text})
    return _alternating(messages)


def _first_name(profile: Profile | None) -> str | None:
    """The first word of their name, which the interviewer's name mustn't be."""
    found = re.search(r"[^\W\d_]+", (profile.display_name or "") if profile is not None else "")
    return found.group() if found else None


def _candidate(profile: Profile | None) -> str:
    """Their name and background, as an interviewer would read them on a resume, or "not given"."""
    if profile is None:
        return "not given"
    parts = [part.strip() for part in (profile.display_name, profile.summary) if part and part.strip()]
    return " ".join(part if ends_a_sentence(part) else f"{part}." for part in parts) or "not given"


Step = Literal["first_answer", "later_answer", "asked_back", "past_the_closer"]  # the model reacts (_NEXT_STEP)
Scripted = Literal["time", "skip", "go_ahead"]  # the code answers (_scripted)


def _step(mock: Mock, place: Place, user_text: str) -> Step | Scripted:
    """What the interviewer does with these words, from where the mock is. At the closer it's their turn to ask, so
    only a moment to think, or not having heard it, keeps it open."""
    said = instead(user_text, again=place.instead == "asked_back")
    if place.question >= mock.closer:
        missed = not place.since and (said == "go_ahead" or (said == "asked_back" and misses_it(user_text)))
        return said if said == "time" or missed else "past_the_closer"
    return said or ("later_answer" if place.since else "first_answer")


# What a reaction is. The examples differ in shape on purpose: given one, every reaction came back in its shape.
_REACT = (
    "pick up one detail they gave, in one short, plain sentence that calls them \"you\" and has no opinion in it. Word it"
    " the way a person would, and not the same way each time, like any of these: Okay, three stores in one summer. You"
    " called every one of them back yourself. It was the second email that worked."
)
_NEXT_STEP: dict[Step, str] = {
    "first_answer": (
        "If that was a long answer that wandered through several things and never settled on one, name two or three of them"
        " and ask which matters most to them, in one short question, and nothing else. Otherwise, check it against each"
        " part of what a complete answer has. A part is there once they've said it plainly, even in a few words. A claim"
        " about themselves with no real example behind it doesn't count. If a part is missing, ask one short question that"
        " gets them to say it, and nothing else. If every part is there, don't ask for more detail or about anything else."
        f" Write [move on] after your reaction, and for the reaction, {_REACT}"
    ),
    "later_answer": (
        f"They've answered your follow-up, so don't ask anything. Only {_REACT} Your next question is asked for you after it."
    ),
    "asked_back": (
        "They asked you something. Answer it in one short sentence, in general terms, with no question. If they ask"
        " what kind of example counts, one from work, school or anywhere else is fine. The question they're on is"
        " asked again for you after it."
    ),
    "past_the_closer": (
        "You've asked all your questions. If they asked you anything, answer in a sentence or two, in general terms."
        " Then thank them in one short sentence and write [step out]. Don't ask anything more."
    ),
}


def build_interviewer_messages(convo: Conversation, user_text: str) -> list[dict]:
    """The interviewer's context: its card, a fixed start line, this mock's lines and nothing else, with no
    memories, then the user's words. The card has the planned question they're on and what a complete answer to
    it has, and never the ones still to come: the code asks those."""
    mock = convo.mock
    assert mock is not None, "only a conversation with a mock has an interviewer"
    turns = _mock_turns(convo, mock)
    place = place_in(mock, turns)
    step = _step(mock, place, user_text)
    assert step in _NEXT_STEP, "the code answers the others itself"
    n = max(place.question, 1)
    target = mock.target
    system = _prompt("interviewer.md").format(
        name=mock.name,
        who=mock.who(),
        title=mock.title,
        company=target.company or "not named. Don't invent one.",
        role=target.role or "not named",
        stage=target.stage or "a first-round interview",
        summary=target.summary or "not given",
        notes=target.notes or "none",
        candidate=_candidate(convo.background.profile),
        question=mock.line(n),
        shows="Nothing. It's their turn to ask." if n == mock.closer else mock.questions[n - 1].shows,
        next_step=_NEXT_STEP[step],
    )
    messages = [{"role": "system", "content": system}, {"role": "user", "content": INTERVIEW_START}]
    messages += [_message(turn, mark_role=False) for turn in turns]
    messages.append({"role": "user", "content": user_text})
    return _alternating(messages)


async def run_turn(
    convo: Conversation,
    user_text: str | None,
    *,
    retrieve: Retrieve,
    chat: Chat,
    timing: TurnTiming,
    tuning: Tuning = Tuning(),
    utcnow: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> AsyncIterator[Spoken]:
    """Yield the reply as speakable segments, each saying who speaks it. user_text=None opens the session."""
    async with aclosing(_turn(convo, user_text, retrieve, chat, timing, tuning, utcnow)) as segments:
        async for spoken in segments:
            if timing.first_segment is None:  # what's said after this isn't on the path to first audio
                timing.first_segment = clock.now()
            yield spoken


def _turn(
    convo: Conversation, user_text: str | None, retrieve: Retrieve, chat: Chat, timing: TurnTiming, tuning: Tuning,
    utcnow: Callable[[], datetime],
) -> AsyncIterator[Spoken]:
    """Who answers: the code's crisis line for a crisis, in every mode, then the opening of the mock the page asked
    for, if it still has to open, then the interviewer while a mock is on, else Wren."""
    if user_text is not None and is_crisis(user_text):
        return _crisis(convo, timing)
    if convo.start and convo.mock is None:
        if user_text is None or not declines_start(user_text):
            return _open_practice(convo, timing)
        convo.start = False
    mock = convo.mock
    if user_text is not None and mock is not None and mock.on:  # the interviewer has the floor
        return _interview(convo, mock, user_text, retrieve, chat, timing, tuning, utcnow)
    return _wren(convo, user_text, retrieve, chat, timing, tuning, utcnow)


async def _crisis(convo: Conversation, timing: TurnTiming) -> AsyncIterator[Spoken]:
    """A crisis: CRISIS_LINE, or CRISIS_AGAIN_LINE when a crisis line was just said, with no retrieval or model
    call. A running mock steps out first, and can be picked back up, though Wren's prompt leaves it out until then
    (_shown_mock)."""
    line = CRISIS_AGAIN_LINE if _crisis_line_just_said(convo) else CRISIS_LINE
    convo.start = False  # no interview opens after it unless they ask
    mock = convo.mock
    if mock is not None and mock.on:
        convo.mock = replace(mock, on=False, resumable=True, last_step_out="crisis")
        timing.switch = "step_out:crisis"
        for spoken in _switch_lines(STEP_OUT):
            yield spoken
    else:
        timing.switch = "crisis"
    # One segment, not one per sentence: Aura says it slower that way, about 156 words a minute against 175 sentence
    # by sentence (measured 2026-12-19, after the owner said it sounded fast; the repeat was the likelier cause).
    yield Spoken(line)


def _crisis_line_just_said(convo: Conversation) -> bool:
    """Wren's last turn was a crisis line, after any step-out lines: all of it, or the start they heard before they
    cut in, as long as that reaches the end of its first sentence. Cut off before that, they heard no help yet."""
    wren = next((turn for turn in reversed(convo.turns) if turn.speaker == "wren"), None)
    if wren is None:
        return False
    heard = wren.text.removeprefix(" ".join(STEP_OUT)).strip()
    return any(line.startswith(heard) and len(heard) > line.index(".") for line in (CRISIS_LINE, CRISIS_AGAIN_LINE))


async def _interview(
    convo: Conversation, mock: Mock, user_text: str, retrieve: Retrieve, chat: Chat, timing: TurnTiming,
    tuning: Tuning, utcnow: Callable[[], datetime],
) -> AsyncIterator[Spoken]:
    """The user's words while the interviewer has the floor. The code checks them first, and ends a mock
    that runs two turns past its closer. If neither stops it, the interviewer reacts in role, and can hand
    the floor back with [step out]. Unless it asked a follow-up, the code then asks the next planned
    question, or the one they're on again when they asked something back. Words that only want a moment, a skip
    or the question again are the code's to answer (_scripted). When Wren takes the floor back, it says so, then
    answers with the mock in view."""
    place = place_in(mock, _mock_turns(convo, mock))  # before this turn
    step = _step(mock, place, user_text)
    closed = step == "past_the_closer"
    unsaved = [_unsaved(mock, "user", user_text)]  # spoken while the interviewer had the floor
    reason = step_out_reason(user_text) or ("done" if closed and len(place.since) >= 2 else None)
    if reason is None and place.question == 0:  # they've heard no question yet, so there's no answer to react to
        if not declines_start(user_text):
            for spoken in _first_question(mock, place):
                yield spoken
            return
        reason = "pause"
    if reason is None and (scripted := _scripted(mock, place, step)):
        for spoken in scripted:
            yield spoken
        return
    if reason is None:
        cues, said = CueFilter(), []
        lead = AGAIN_LEAD if step == "asked_back" else NEXT_LEAD
        reply = _reply(
            build_interviewer_messages(convo, user_text), chat, timing, cues, mock=mock.id,
            fallback=RETRY_LINE if closed else lead, acts_on=("step_out",) if closed else ("step_out", "move_on"),
        )
        if not closed:
            reply = _one_reaction(reply, timing, follow_up=step == "first_answer")
        async with aclosing(reply) as lines:
            async for spoken in lines:
                said.append(spoken)
                yield spoken
        if cues.cue is None or cues.cue.kind == "move_on":  # the interview goes on
            # [move on] says it asked nothing, so only a question mark at the very end says otherwise. A reaction taken
            # for a question here would leave the interviewer silent.
            followed_up = any(map(asks, said)) if cues.cue is None else any(line.endswith("?") for line in said)
            if closed or followed_up:  # answering them was the turn, or the follow-up is
                return
            if not said:  # only a cue, or nothing but questions it mustn't ask
                yield Spoken(lead, mock=mock.id)
            n = place.question + 1
            line, q = place.asking(mock) if step == "asked_back" else (mock.line(n), n)
            yield Spoken(line, mock=mock.id, q=q)
            return
        reason = "done" if closed else "cue"
        if said:
            unsaved.append(_unsaved(mock, "wren", " ".join(said)))
    convo.mock = replace(mock, on=False, resumable=reason in _RESUMABLE, last_step_out=reason)
    timing.switch = f"step_out:{reason}"
    for spoken in _switch_lines(STEP_OUT):
        yield spoken
    wren = _wren(convo, user_text, retrieve, chat, timing, tuning, utcnow, step_out=reason, unsaved=unsaved)
    async with aclosing(wren) as reply:
        async for spoken in reply:
            yield spoken


def _first_question(mock: Mock, place: Place) -> list[Spoken]:
    """The interviewer's opening lines: its introduction, unless they've heard some of it, then question one."""
    introduction = [] if place.introduced else [Spoken(mock.introduction(), mock=mock.id)]
    return [*introduction, Spoken(mock.line(1), mock=mock.id, q=1)]


def _scripted(mock: Mock, place: Place, step: Step | Scripted) -> list[Spoken]:
    """What the interviewer says to words that need no model: a moment to think, the next question when they skip one,
    or the question they cut in on, whole. Empty for any other step."""
    if step == "time":
        return [Spoken(TIME_LINE, mock=mock.id)]
    if step == "skip":
        line, q = mock.line(place.question + 1), place.question + 1
    elif step == "go_ahead":
        line, q = place.asking(mock)
    else:
        return []
    return [Spoken(FINE_LEAD, mock=mock.id), Spoken(line, mock=mock.id, q=q)]


async def _one_reaction(
    reply: AsyncIterator[Spoken], timing: TurnTiming, *, follow_up: bool
) -> AsyncIterator[Spoken]:
    """What's kept of the interviewer's reply, before a planned question: its first sentence that asks nothing
    (questions.asks), then with follow_up, its first that asks something. Nothing after the follow-up is kept,
    and no other sentence is spoken. The reply is still read to its end, so a [step out] after them steps out,
    and dropping a sentence never asks the model again. A dropped question records reply_repair
    "dropped_question", unless the claim guard, which comes first, dropped a claim."""
    stated, followed_up, dropped, more = False, False, False, False
    async with aclosing(reply) as sentences:
        async for spoken in sentences:
            if asks(spoken):
                if not follow_up or followed_up:
                    dropped = True
                    continue
                followed_up = True
            elif stated or followed_up:
                more = True
                continue
            else:
                stated = True
            yield spoken
    if dropped:
        logger.warning("chat model %s asked a question that isn't its to ask, dropped it", timing.model)
        if timing.reply_repair != "dropped_claim":
            timing.reply_repair = "dropped_question"
    if more:
        logger.warning("chat model %s reacted in more than one sentence, kept the first", timing.model)


async def _wren(
    convo: Conversation, user_text: str | None, retrieve: Retrieve, chat: Chat, timing: TurnTiming, tuning: Tuning,
    utcnow: Callable[[], datetime], *, step_out: str | None = None, unsaved: Sequence[HistoryTurn] = (),
) -> AsyncIterator[Spoken]:
    """Wren's reply, with memories for the user's words. step_out says why Wren just took the floor back
    from the interviewer, and unsaved holds this turn's mock lines. Otherwise, a [mock] cue in a reply to
    the user's words starts a mock, or picks a paused one back up."""
    hits = [] if user_text is None else await _retrieve_memories(user_text, retrieve, timing, tuning)
    now = utcnow()
    messages = build_messages(convo, user_text, hits, now, tuning, step_out=step_out, unsaved=unsaved, heard_by=timing.input)
    fits = None
    if user_text is None:  # the opening acts on no cue, and is held until it's whole to check it
        lead, today = _opening_lead(convo, now, tuning), now.astimezone(ZoneInfo(convo.tz)).date()
        cues, fallback = None, fixed_line(lead, today)
        if lead.kind == "how_did_it_go" and lead.event is not None:
            timing.asked_about = lead.event.id  # its save marks the row asked, so it's never asked about again
        fits = _fits_first_opening if lead.kind == "first" else _fits_opening
    elif step_out is not None:  # nor does the reply that just stepped out: a [mock] there is dropped
        cues, fallback = None, RETRY_LINE
    else:
        cues, fallback = CueFilter(), RETRY_LINE
    # A reply with the mock in view, after a step-out or on a later turn that can debrief, gets more room than the
    # usual cap: debriefs ran into it and lost their fix.
    in_view = _shown_mock(convo, _recent(convo, tuning), step_out) is not None
    max_tokens = tuning.max_step_out_tokens if in_view else None
    interviewer = convo.mock.name if convo.mock is not None else None  # Wren never speaks as the interviewer
    reply = _reply(
        messages, chat, timing, cues, mock=None, fallback=fallback, acts_on=("mock",), max_tokens=max_tokens,
        interviewer=interviewer, fits=fits,
    )
    async with aclosing(reply) as reply:
        async for spoken in reply:
            yield spoken
    if cues is not None and cues.cue is not None:
        mock = convo.mock
        if mock is not None and _resumes(mock, cues.cue):
            switch = _pick_back_up(convo, mock, timing)
        else:
            switch = _hand_off(convo, _target(convo, plain_company(cues.cue.company)), timing)
        async with aclosing(switch) as lines:
            async for spoken in lines:
                yield spoken


async def _retrieve_memories(
    user_text: str, retrieve: Retrieve, timing: TurnTiming, tuning: Tuning
) -> list[SearchHit]:
    """Memories for the user's words, within the deadline. Failing never fails the turn."""
    hits: list[SearchHit] = []
    timing.retrieval_start = clock.now()
    try:
        found = await asyncio.wait_for(retrieve(user_text), tuning.retrieval_timeout_s)
        hits = list(found.hits[: tuning.memories_k])
        timing.retrieval_fallback = found.fallback
    except TimeoutError:  # before Exception, which would record it as "error:TimeoutError"
        logger.warning("retrieval took over %.1f s, answering without memories", tuning.retrieval_timeout_s)
        timing.retrieval_fallback = "timeout"
    except Exception as e:  # the live path never fails on retrieval
        logger.warning("retrieval failed, answering without memories: %s: %s", type(e).__name__, e)
        timing.retrieval_fallback = f"error:{type(e).__name__}"
    timing.retrieval_end = clock.now()
    timing.memories = len(hits)
    timing.memory_ids = tuple(hit.id for hit in hits)
    return hits


def _target(convo: Conversation, company: str | None) -> Target:
    """What a mock for this company is for, or with none named, for what this session was opened to practice."""
    background = convo.background
    roles = background.profile.target_roles if background.profile else ()
    return resolve_target(company, background.jobs, background.interviews, roles, job=convo.job)


async def _open_practice(convo: Conversation, timing: TurnTiming) -> AsyncIterator[Spoken]:
    """Open the mock the page asked for: Wren says it's an AI and what comes next, then hands off."""
    missing = convo.job != GENERAL and all(job.id != convo.job for job in convo.background.jobs)
    target = _target(convo, None)
    for line in opening_lines(target.company, missing=missing):
        yield Spoken(line)
    async with aclosing(_hand_off(convo, target, timing)) as lines:
        async for spoken in lines:
            yield spoken


async def _hand_off(convo: Conversation, target: Target, timing: TurnTiming) -> AsyncIterator[Spoken]:
    """Start a mock for this target: Wren's switch line, the interviewer's introduction, then its first question.
    All of it is scripted, so nothing waits on a model."""
    mock_id = convo.next_mock_id()
    name = interviewer_name(convo.session_id, mock_id, avoid=_first_name(convo.background.profile))
    mock = Mock(mock_id, name, interviewer_title(target.stage), target)
    convo.mock, timing.switch = mock, "mock_start"
    for spoken in (*_switch_lines(STEP_IN), *_first_question(mock, place_in(mock, ()))):
        yield spoken


def _resumes(mock: Mock, cue: Cue) -> bool:
    """Whether a [mock] cue picks this mock back up: it was paused, and the cue names no company, or the same one."""
    company = plain_company(cue.company)
    return mock.resumable and (company is None or same_company(company, mock.target.company))


async def _pick_back_up(convo: Conversation, mock: Mock, timing: TurnTiming) -> AsyncIterator[Spoken]:
    """Resume the paused mock, with the same interviewer and no model call: Wren's switch line, then the question
    they were on, again. The last thing they said in the mock made Wren step out, so it's left out, and so is
    whatever the interviewer said to it."""
    lines = _mock_turns(convo, mock)
    last = max((i for i, turn in enumerate(lines) if turn.speaker == "user"), default=len(lines))
    place = place_in(mock, lines[:last])
    mock = replace(mock, on=True, resumable=False, last_step_out=None)
    convo.mock, timing.switch = mock, "mock_resume"
    for spoken in _switch_lines(STEP_BACK_IN):
        yield spoken
    if place.question == 0:
        for spoken in _first_question(mock, place):
            yield spoken
    else:
        line, q = place.asking(mock)
        yield Spoken(line, mock=mock.id, q=q)


def _switch_lines(lines: tuple[str, ...]) -> list[Spoken]:
    """Wren's scripted lines as the floor changes hands. The first is the switch line."""
    return [Spoken(line, switch=i == 0) for i, line in enumerate(lines)]


def _unsaved(mock: Mock, speaker: Literal["user", "wren"], text: str) -> HistoryTurn:
    """One of this turn's mock lines. The session saves it after the reply, so it has no id yet."""
    return HistoryTurn("", speaker, text, mock=mock.id, in_role=speaker == "wren")


# What a later model call reports goes on the turn's timing. Its clock times don't: the turn's path
# to first audio started before it, with a scripted line or an earlier call's reply.
_COPIED_BACK = ("model", "chat_fallback", "finish_reason", "completion_tokens", "reply_repair", "held_ms")


async def _reply(
    messages: list[dict], chat: Chat, timing: TurnTiming, cues: CueFilter | None, *, mock: int | None, fallback: str,
    acts_on: tuple[str, ...] = (), max_tokens: int | None = None, interviewer: str | None = None,
    fits: Callable[[list[str]], bool] | None = None,
) -> AsyncIterator[Spoken]:
    """One model call's reply, as segments spoken by Wren (mock=None) or by that mock's interviewer.

    A reply with no whole sentence is asked for once more, before any of it is spoken, and if that
    fails too, fallback is said instead. Each attempt runs through a cue filter, so a cue is never
    spoken, and it ends the reply. Pass cues when the caller acts on some, and acts_on says which kinds:
    [mock] for Wren, [step out] and [move on] for the interviewer. Such a cue counts as a whole reply, and
    cues.cue holds it afterwards. Any other cue is dropped, so a reply that was only a dropped cue is asked
    for again.
    max_tokens, when given, replaces the chat's usual cap for every attempt.

    A sentence that claims to be human or a real person is never spoken (claims_to_be_human). It ends
    the reply, and what came before it stands: the stream closes and the rest is dropped, a cue
    included. With nothing spoken, it's a reply to ask for again. For Wren's own replies, interviewer
    is the mock's name, so Wren can't speak as the interviewer either.

    With fits (the opening's checks: _fits_opening, or _fits_first_opening at a first session), each
    attempt's sentences are held until it ends, and spoken only if fits takes them all. An attempt that misses is asked for again like one with no whole
    sentence, but keeps its reasoning, and the second attempt spoken after it records "reshaped". call.held_ms
    is how long the spoken attempt was held.

    The call that runs before anything is spoken (run_turn sets timing.first_segment at the first
    segment) writes the turn's timing. A later one writes a scratch timing and copies back what it
    says about the model (_COPIED_BACK). context_tokens adds each prompt once, however many attempts.
    """
    found = cues if cues is not None else CueFilter()
    cap = {} if max_tokens is None else {"max_tokens": max_tokens}  # like retry, passed only when it isn't the usual
    name_to_guard = interviewer if mock is None else None  # the interviewer itself may say its own name
    call = timing if timing.first_segment is None else TurnTiming(timing.turn, timing.mode, timing.input)
    # rough, no tokenizer for every model
    timing.context_tokens = (timing.context_tokens or 0) + sum(len(m["content"]) for m in messages) // 4
    call.llm_start = clock.now()
    try:
        claim: str | None = None  # the sentence the attempt before was cut at, a claim to be human
        missed = False  # the attempt before missed fits
        for attempt in range(2):
            found.reset()
            spoke, held, first_held = False, [], 0.0
            # The second ask runs at low reasoning (retry=True) after a reply with no whole sentence, which reasoning
            # that filled the budget can cause. After a dropped claim or a missed shape it keeps its reasoning: at low,
            # gpt-oss invented stories the user never told.
            low = attempt > 0 and claim is None and not missed
            reshaping = missed
            stream = chat(messages, call, retry=True, **cap) if low else chat(messages, call, **cap)
            claim, missed = None, False
            async with aclosing(_whole_sentences(_until_cue(stream, found), call)) as segments:
                async for text in segments:
                    if claims_to_be_human(text, name_to_guard):  # leaving the loop closes the stream
                        found.reset()  # a cue after it goes too
                        claim, call.reply_repair = text, "dropped_claim"
                        break
                    if fits is None:
                        spoke = True
                        yield Spoken(text, mock=mock)
                    else:  # held until the attempt ends
                        if not held:
                            first_held = clock.now()
                        held.append(text)
            if held and fits(held):
                call.held_ms = round((clock.now() - first_held) * 1000)
                spoke = True
                for text in held:
                    yield Spoken(text, mock=mock)
            elif held:  # the counts, never the words
                missed = True
                logger.warning(
                    "chat model %s missed the opening's checks with %d sentences and %d words%s",
                    call.model, len(held), sum(len(text.split()) for text in held),
                    " again" if attempt else ", asking again",
                )
            if found.cue is not None and (cues is None or found.cue.kind not in acts_on):
                logger.warning("chat model %s wrote %s where it isn't acted on, dropped it", call.model, found.cue)
                found.reset()
            if claim is not None:  # the sentence, cut short, so a line the patterns took wrongly can be found later
                logger.warning(
                    "chat model %s claimed to be human, dropped %r and what followed%s",
                    call.model, claim[:80], "" if spoke else (", again" if attempt else ", asking again"),
                )
            if spoke or found.cue is not None:
                if attempt and call.reply_repair != "dropped_claim":  # a dropped claim is the repair to see
                    call.reply_repair = "reshaped" if reshaping else "retried"
                return
            if claim is None and not missed:
                logger.warning(
                    "chat model %s sent no whole sentence (finish %s)%s",
                    call.model, call.finish_reason, " again" if attempt else ", asking again",
                )
        call.reply_repair = "gave_up"
        yield Spoken(fallback, mock=mock)
    finally:
        if call is not timing:
            for name in _COPIED_BACK:
                if (value := getattr(call, name)) is not None:
                    setattr(timing, name, value)


async def _until_cue(deltas: AsyncIterator[str], cues: CueFilter) -> AsyncIterator[str]:
    """The reply's text up to its first cue. The cue closes the stream, which stops generation. Text
    held back in case it was a cue comes out at the end if it wasn't one."""
    async with aclosing(deltas) as stream:
        async for delta in stream:
            if text := cues.feed(delta):
                yield text
            if cues.cue is not None:
                return
    if held := cues.flush():
        yield held


async def _whole_sentences(deltas: AsyncIterator[str], timing: TurnTiming) -> AsyncIterator[str]:
    segmenter, reply = Segmenter(), ""
    async with aclosing(deltas) as stream:
        async for delta in stream:
            seen, reply = len(reply), reply + delta
            glued = _GLUED_ANSWER.search(reply)
            if glued is not None:  # the second answer starts at glued.end(), maybe in an earlier delta
                segmenter.unfeed(max(seen - glued.end(), 0))  # fed already, but only part of one word: not spoken
                delta = delta[: max(glued.end() - seen, 0)]
            for segment in segmenter.feed(delta):
                yield segment
            if glued is not None:  # closing the stream stops generation
                timing.reply_repair = "dropped_stacked"
                logger.warning("chat model %s started a second answer, dropped it", timing.model)
                break
    for tail in segmenter.flush():
        if ends_a_sentence(tail):
            yield tail
        else:
            timing.reply_repair = "dropped_tail"
            logger.warning(
                "chat model %s stopped mid-sentence (finish %s), dropped the unfinished tail",
                timing.model, timing.finish_reason,
            )

