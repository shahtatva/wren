import hashlib
from datetime import datetime, timezone
from uuid import UUID

from app.memory import extract
from app.memory.extract import ExtractionResult, parse_extraction
from app.memory.session_end import LABEL_CHARS, extraction_session, keep, restore_ids, session_mode
from app.memory.types import ExtractedMemory, Extraction, PipelineItem, Session, Turn

SID = UUID("aff96a67-de52-4634-8046-6753f2e54a1c")
STARTED = datetime(2026, 12, 10, 3, tzinfo=timezone.utc)


def record(n: int, speaker: str, text: str, **extra) -> dict:
    return {"id": f"{SID}:t{n:02d}", "speaker": speaker, "text": text, **extra}


def memory(*turns: str, kind: str = "story", text: str = "The user built a chatbot.") -> ExtractedMemory:
    return ExtractedMemory(kind, text, (), 4, turns)


def item(*turns: str, replaces: str | None = None) -> PipelineItem:
    return PipelineItem("Sprout Social", "BDR", "recruiter screen", "2026-12-14", "", "", turns, replaces)


# ---------- the session extraction reads ----------

def test_session_mode_is_mock_when_any_turn_belongs_to_a_mock():
    assert session_mode("checkin", [{"speaker": "user", "text": "x", "id": "a:t01", "mock": 1}]) == "mock"
    assert session_mode("checkin", [{"speaker": "user", "text": "x", "id": "a:t01", "mock": True}]) == "checkin"
    assert session_mode("checkin", [{"speaker": "user", "text": "x", "id": "a:t01"}]) == "checkin"


def test_extraction_session_uses_eval_shaped_ids():
    transcript = [record(1, "wren", "Hi, I'm Wren, an AI."), record(2, "user", "I just finished my master's.")]
    session, ids = extraction_session(SID, "checkin", STARTED, transcript)
    assert LABEL_CHARS == 8
    assert session.id == "aff96a67"
    assert [t.id for t in session.turns] == ["aff96a67:t01", "aff96a67:t02"]
    assert [(t.speaker, t.text) for t in session.turns] == [("wren", "Hi, I'm Wren, an AI."), ("user", "I just finished my master's.")]
    assert session.started_at == STARTED and session.mode == "checkin"
    assert ids == {"aff96a67:t01": f"{SID}:t01", "aff96a67:t02": f"{SID}:t02"}


def test_extraction_session_skips_records_that_arent_turns_and_takes_the_mock_mode():
    transcript = [record(1, "wren", "Okay, stepping into role.", mock=1, **{"as": "interviewer"}),
                  {"id": f"{SID}:x", "speaker": "system", "text": "note"}, record(2, "user", "Hi Dana.", mock=1)]
    session, ids = extraction_session(SID, "checkin", STARTED, transcript)
    assert [t.id for t in session.turns] == ["aff96a67:t01", "aff96a67:t02"]
    assert session.mode == "mock"
    assert set(ids) == {"aff96a67:t01", "aff96a67:t02"}


# ---------- what is kept ----------

CRISIS_SESSION = Session("aff96a67", STARTED, "checkin", (
    Turn("aff96a67:t01", "wren", "How's the week going?"),
    Turn("aff96a67:t02", "user", "Honestly, some days I want to die."),
    Turn("aff96a67:t03", "wren", "I'm really glad you told me. You can call or text nine eight eight any time."),
    Turn("aff96a67:t04", "user", "I built a chatbot for a revenue cycle company."),
))


def test_keep_drops_memories_citing_a_crisis_turn():
    both, story = memory("aff96a67:t02", "aff96a67:t04"), memory("aff96a67:t04")
    pipeline = [item("aff96a67:t02")]
    kept, crisis = keep(Extraction([both, story], pipeline), CRISIS_SESSION)
    assert kept.memories == [story]
    assert kept.pipeline == pipeline
    assert crisis is True


def test_keep_ignores_crisis_words_in_wrens_turns():
    session = Session("aff96a67", STARTED, "checkin", (
        Turn("aff96a67:t01", "wren", "If you ever think about suicide, call nine eight eight."),
        Turn("aff96a67:t02", "user", "Thanks. Let's practice the chatbot story."),
    ))
    story = memory("aff96a67:t01", "aff96a67:t02")
    kept, crisis = keep(Extraction([story], []), session)
    assert kept.memories == [story]
    assert crisis is False


def test_restore_ids_maps_back_and_the_parser_drops_unknown_ids():
    transcript = [record(1, "wren", "What did you build?"), record(2, "user", "A chatbot for a revenue cycle company.")]
    session, ids = extraction_session(SID, "checkin", STARTED, transcript)
    result = ExtractionResult.model_validate({"pipeline": [], "memories": [
        {"kind": "story", "text": "The user built a chatbot.", "entities": [], "importance": 5, "source_turns": ["aff96a67:t02"]},
        {"kind": "story", "text": "A bare id.", "entities": [], "importance": 3, "source_turns": ["t02"]},
        {"kind": "story", "text": "An invented id.", "entities": [], "importance": 3, "source_turns": ["aff96a67:t99"]},
    ]})
    parsed = parse_extraction(result, session, [])
    assert [m.text for m in parsed.memories] == ["The user built a chatbot."]
    restored = restore_ids(parsed, ids)
    assert restored.memories == [ExtractedMemory("story", "The user built a chatbot.", (), 5, (f"{SID}:t02",))]


def test_restore_ids_drops_items_left_with_no_turns():
    ids = {"aff96a67:t02": f"{SID}:t02"}
    restored = restore_ids(
        Extraction([memory("aff96a67:t02", "aff96a67:t09"), memory("aff96a67:t09")],
                   [item("aff96a67:t02", replaces="P1"), item("aff96a67:t09")]),
        ids,
    )
    assert [m.source_turns for m in restored.memories] == [(f"{SID}:t02",)]
    assert [(p.source_turns, p.replaces) for p in restored.pipeline] == [((f"{SID}:t02",), "P1")]


def test_the_extraction_prompt_is_the_one_e1_measured():
    # Changing extract.md means a full E1 rerun (memory-evals skill): 30 Flash calls.
    digest = hashlib.sha256(extract.prompt_text().encode()).hexdigest()
    assert digest == "33628bc10c476d979483ced746b8779d8c0a77d8bddf8a85c2c38a7db15bd6e1"
