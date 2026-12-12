"""The owner's spoken or typed controls that code catches, not the model: "stop listening" mutes the mic.
Design: docs/superpowers/specs/2026-12-10-listening-controls-design.md, section 8.

Like a step-out, it counts only as the whole message, after the same openers and trailers ("Okay,
Wren, stop listening for now."), so an answer that holds the words ("I learned to stop listening to the
noise") goes on. A question about muting ("Why can't I mute you?") goes to the model, which the persona
tells the truth about the controls. "Pause" isn't here: in a mock it steps out and holds. A crisis
always comes first: a message the crisis pattern matches never mutes.
"""

import re

from app.mock import _CRISIS, _OPENERS, _TRAILERS

_APOSTROPHES = str.maketrans("‘’", "''")
_MIC = r"(?:(?:the|my|your)\s+)?(?:mic|mike|microphone)"
_REQUEST = (
    r"(?:(?:(?:can|could|would|will)\s+you|i\s+(?:want|need)\s+you\s+to)\s+(?:please\s+)?(?:just\s+)?)?"
)
_CORE = (
    r"(?:stop\s+listening(?:\s+to\s+me)?"
    r"|(?:don'?t|do\s+not)\s+listen(?:\s+to\s+me)?"
    rf"|mute(?:\s+(?:yourself|{_MIC}))?"
    r"|go\s+on\s+mute"
    rf"|turn\s+off\s+{_MIC}|turn\s+{_MIC}\s+off"
    r"|stop\s+hearing\s+me)"
)
# As a step-out's trailers, plus a closing "okay" or "thanks": "Stop listening for a bit, okay?"
_CLOSERS = r"(?:\W+(?:okay|ok|thanks|thank\s+you))*"
_MUTE = re.compile(rf"^\W*{_OPENERS}{_REQUEST}{_CORE}{_TRAILERS}{_CLOSERS}\W*$", re.IGNORECASE)


def wants_mute(text: str) -> bool:
    """The whole message asks Wren to stop listening, and it isn't a crisis."""
    text = text.translate(_APOSTROPHES).strip()
    if not text or _CRISIS.search(text):
        return False
    return _MUTE.match(text) is not None
