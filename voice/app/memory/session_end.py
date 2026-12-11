"""Session-end extraction: after each live session, its memories, pipeline rows and a one-sentence summary.

Design: docs/superpowers/specs/2026-11-16-session-end-extraction-design.md.

What the model reads matches what E1 measured. Live turn ids are "<session uuid>:t05", and the model sees
"<first 8 hex of the uuid>:t05" (the eval's "maya-s03:t07" shape). The full ids are mapped back before
anything is written, so a long id copied wrong can't silently drop a memory. A session with any mock turn is
extracted as a mock, since live mocks start inside check-ins and the prompt's role-play line depends on the
mode. Memories that cite a user turn the crisis check flags are dropped (pipeline items stay: they hold dates
and stages, not words about how someone is), and that session gets no summary.
"""

from dataclasses import replace
from datetime import datetime
from uuid import UUID

from app import mock
from app.memory.types import Extraction, Session, Turn

LABEL_CHARS = 8  # the session label the model sees: the uuid's first 8 hex characters
SPEAKERS = ("user", "wren")


def _in_a_mock(record: dict) -> bool:
    # The transcript is jsonb, so only a whole number is a mock id, and a bool isn't one.
    saved = record.get("mock")
    return isinstance(saved, int) and not isinstance(saved, bool)


def session_mode(mode: str, transcript: list[dict]) -> str:
    """"mock" when any turn belongs to a mock, else the mode the session was saved with."""
    return "mock" if any(_in_a_mock(r) for r in transcript) else mode


def extraction_session(
    session_id: UUID, mode: str, started_at: datetime, transcript: list[dict]
) -> tuple[Session, dict[str, str]]:
    """The session as extract() reads it, with eval-shaped turn ids, and a map from each short id to the saved
    one. Records that aren't a user or Wren turn are skipped."""
    label = str(session_id)[:LABEL_CHARS]
    turns, ids = [], {}
    for r in transcript:
        if r.get("speaker") not in SPEAKERS:
            continue
        full = str(r["id"])
        short = f"{label}:{full.rsplit(':', 1)[-1]}"
        ids[short] = full
        turns.append(Turn(short, r["speaker"], str(r.get("text", ""))))
    return Session(label, started_at, session_mode(mode, transcript), tuple(turns)), ids


def keep(extraction: Extraction, session: Session) -> tuple[Extraction, bool]:
    """Drop every memory that cites a user turn the crisis check flags. Pipeline items stay. The flag says
    whether any user turn was one. The eval's atomic arm applies this too, so E1 measures what runs live."""
    crisis = {t.id for t in session.turns if t.speaker == "user" and mock.is_crisis(t.text)}
    memories = [m for m in extraction.memories if not crisis.intersection(m.source_turns)]
    return Extraction(memories, list(extraction.pipeline)), bool(crisis)


def restore_ids(extraction: Extraction, ids: dict[str, str]) -> Extraction:
    """Map each source turn back to its saved id. An id the map doesn't know is dropped, and a memory or item
    left with no turns is dropped."""
    def full(turns: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(ids[t] for t in turns if t in ids)

    memories = [replace(m, source_turns=full(m.source_turns)) for m in extraction.memories]
    pipeline = [replace(p, source_turns=full(p.source_turns)) for p in extraction.pipeline]
    return Extraction([m for m in memories if m.source_turns], [p for p in pipeline if p.source_turns])
