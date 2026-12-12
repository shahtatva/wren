"""Decide when the user has finished their turn.

Finalized transcripts collect in a buffer. A candidate end is a final that Finalize
produced (the session sends Finalize when its silence detector hears the user stop) or
a final with Deepgram's own speech_final, whichever comes first. A think hold then waits
a little longer: `hold_for` gets the buffered words and says how long. The session makes
it longer when the words sound unfinished (sounds_unfinished) and in mocks, where people
pause to think mid-answer. New words or resumed speech cancel the hold. UtteranceEnd is
the backstop for noisy rooms.

Neither ends a turn while the session's silence detector hears the user talking again
(`speaking`): a final can arrive for a pause they've already ended. Both then keep the
finals buffered and wait at most `utterance_end_wait_s`, so a room too noisy to ever go
quiet still commits. New words cancel the wait, and the final for them is the next
candidate end.
Pure logic: the caller passes the time in.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass

from app.mock import step_out_reason
from app.voice.events import Transcript, UtteranceEnd


# Does it sound finished? (docs/superpowers/specs/2026-12-10-listening-controls-design.md, section 2.) Nova-3's
# punctuation can't decide it: smart_format puts a period at a pause mid-sentence ("but it is not. Being
# received."). The word the words end on is the stronger sign.
_NEEDS_MORE = frozenset((
    # conjunctions
    "and but or so because cause since while although though if when whether then that which who where "
    # prepositions
    "to of in on at for with from about into like as than "
    # articles and determiners
    "the a an my our their his her its this these those some "
    # fillers
    "um uh er hmm "
    # linking verbs and auxiliaries that end a clause
    "is are was were be been have has had will would can could should"
).split())
_FILLER_PAIRS = frozenset({("you", "know"), ("i", "mean")})
# "I think so." ends on "so" but is finished.
_SO_FINISHED = frozenset({"think", "hope", "guess", "believe", "suppose"})
# In a mock, a short answer that stops on its subject ("Well, I") hasn't started yet.
_SUBJECTS = frozenset({"i", "we", "they", "he", "she"})
_MOCK_SHORT = 4  # words: in a mock, fewer than this is a false start, if it stops on a word that needs more
_TRAILS_OFF = re.compile(r"(?:,|-|–|—|\.\.\.|…)\s*$")
# Nova-3 (smart_format) closes a sentence it thinks is done with . ? or !, maybe inside a quote or bracket.
_CLOSES = re.compile(r"[.?!][\"'”’)\]]*\s*$")
_WORD = re.compile(r"[a-z0-9']+")  # "My screen is at 3." ends on the number


def sounds_unfinished(text: str, *, mock: bool = False) -> bool:
    """True when the words sound like the speaker hasn't finished: Nova-3 didn't close them with . ? or !, they
    trail off with a comma, a dash or an ellipsis, or they end on a word that needs more after it even with a
    stop ("with."). In a mock, a very short answer that stops on its subject counts too ("Well, I."), unless
    it's a step-out phrase. The missing stop is the strongest sign: on the owner's phone check (2026-12-12)
    all 33 finished turns so far had one, and none of the 6 cut-offs ("…studio, we", "We basically")."""
    text = text.strip()
    if not text:
        return False
    if _TRAILS_OFF.search(text) or not _CLOSES.search(text):
        return True
    words = _WORD.findall(text.lower().replace("’", "'"))
    if not words:
        return False
    last = words[-1]
    if tuple(words[-2:]) in _FILLER_PAIRS:
        return True
    if last == "so" and len(words) >= 2 and words[-2] in _SO_FINISHED:
        return False
    if last in _NEEDS_MORE:
        return True
    return mock and len(words) < _MOCK_SHORT and last in _SUBJECTS and step_out_reason(text) is None


@dataclass(frozen=True)
class Commit:
    text: str
    speech_end: float  # audio seconds where the user's last word ended


class EndOfTurn:
    def __init__(self, hold_for: Callable[[str], float], utterance_end_wait_s: float = 1.0):
        self.hold_for = hold_for  # the think hold for these words, in seconds
        self.utterance_end_wait_s = utterance_end_wait_s
        self.clear()

    def clear(self) -> None:
        self._finals: list[str] = []
        self._interim = ""
        self._last_word_end: float | None = None
        self._deadline: float | None = None

    @property
    def last_word_end(self) -> float | None:
        """Audio seconds where the last final it holds ended."""
        return self._last_word_end

    def has_words(self) -> bool:
        return bool(self._finals or self._interim)

    def caption(self) -> str:
        return " ".join([*self._finals, self._interim]).strip()

    def _commit(self) -> Commit | None:
        text = " ".join(self._finals).strip()
        speech_end = self._last_word_end
        self.clear()
        if not text or speech_end is None:
            return None
        return Commit(text, speech_end)

    def _candidate_end(self, now: float) -> Commit | None:
        hold = self.hold_for(" ".join(self._finals))
        if hold <= 0:
            return self._commit()
        self._deadline = now + hold
        return None

    def on_transcript(self, t: Transcript, now: float, speaking: bool = False) -> Commit | None:
        text = t.text.strip()
        if text:
            self._deadline = None  # they're still talking
        if not t.is_final:
            if text:
                self._interim = text
            return None
        self._interim = ""  # any final settles the interim, an empty one too: it was noise, not words
        if text:
            self._finals.append(text)
            self._last_word_end = t.end
        if (t.speech_final or t.from_finalize) and self._finals:
            if speaking:  # a final for a pause they've already ended: wait for the next one, or for quiet
                self._deadline = now + self.utterance_end_wait_s
                return None
            return self._candidate_end(now)
        return None

    def speech_resumed(self) -> None:
        """The silence detector heard the user again: don't commit on the old pause."""
        self._deadline = None

    def on_utterance_end(self, e: UtteranceEnd, now: float, speaking: bool = False) -> Commit | None:
        if e.last_word_end < 0 or not self._finals:
            return None
        if speaking:  # wait for quiet, but not for ever: a noisy room may never go quiet
            self._deadline = now + self.utterance_end_wait_s
            return None
        return self._commit()

    def poll(self, now: float) -> Commit | None:
        if self._deadline is not None and now >= self._deadline:
            return self._commit()
        return None
